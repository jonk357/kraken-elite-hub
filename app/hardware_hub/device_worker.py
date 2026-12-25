# SPDX-License-Identifier: GPL-3.0-or-later
"""Hardware Hub — worker threads for slow device calls, so the window never waits on a device."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait

from PySide6.QtCore import QCoreApplication, QEventLoop, QObject, Qt, Signal

# Device calls run one at a time, in the order they were made: lights, the pump's display and
# looking for devices on one thread, the fan writes on another (cooling). A light or display call
# that is slow, or hangs, never holds up a fan: the temperature fail-safe and every Apply of the
# fans go through their own thread (F34).
_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="device")
_cooling = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cooling")
_waits = 0  # off_ui and cooling calls the Qt thread is inside right now (they can nest)
_cooling_waits = 0  # how many of them are fan writes
# Once the application quits, the Qt thread waits for device calls under way this long, in all.
# main() then goes on to hand the fans back even if a call hangs (N1, F34).
QUIT_WAIT_S = 2
_quit_by = None  # time.monotonic() after which no device call is waited for or made: set at the quit
_last = None  # the newest call queued on the device worker: once it has ended, all have (one thread, in order)


class _Done(QObject):
    """Carries "the call has finished" from the worker to the Qt thread."""
    fired = Signal()


def waiting() -> bool:
    """Is the Qt thread inside off_ui or cooling right now?

    A timer that fires then runs inside that call's wait: device work it started would mix into
    the waiting code's own sequence and hold that code up until it is done too. Timers ask this
    first and leave their device work for the next tick.
    """
    return _waits > 0


def cooling_waiting() -> bool:
    """Is the Qt thread inside a fan write (cooling) right now? The temperature fail-safe asks
    this, not waiting(): it never writes into a run that is writing fans, and it does not wait for
    the lights or the pump's display."""
    return _cooling_waits > 0


def busy() -> bool:
    """Is a call on the device worker under way, or queued? Such a call may hold the pump, so the
    app's exit does not give up its instance lock while there is one (X2)."""
    return _last is not None and not _last.done()


def later(func, *args, **kwargs):
    """Queue a device call behind the others without waiting for it: returns its future.

    For work whose result the window takes when it comes (the lights page's first look). waiting()
    stays as it is, so the window's clocks go on; an off_ui call made meanwhile runs after it, in
    turn, as every call on the one worker does."""
    global _last
    _last = _worker.submit(func, *args, **kwargs)
    return _last


def off_ui(func, *args, **kwargs):
    """Run a blocking device call on the device worker; return what it returns, raise what it raises.

    On the Qt thread (Python's main thread, as in hardware.pump_snapshot): that thread goes on
    handling events until the call is done, so the window repaints, moves and answers the
    compositor instead of showing "not responding". The caller's code still reads top to bottom,
    and with one worker the calls happen in the order they are made.

    Events handled meanwhile can run other code of the window. That code must not start device
    work of its own: the window locks its controls (MainWindow._set_busy), timers ask waiting(),
    and the display tab holds its LCD pushes back while it has a job under way (_applying).

    From any other thread (the worker itself, the LCD threads) or without a Qt application the
    call simply runs here.
    """
    return _run(_worker, func, args, kwargs)


def cooling(func, *args, **kwargs):
    """off_ui for a fan write: the same, on the fans' own thread."""
    return _run(_cooling, func, args, kwargs)


def _run(pool, func, args, kwargs):
    global _waits, _cooling_waits, _quit_by, _last
    if QCoreApplication.instance() is None or threading.current_thread() is not threading.main_thread():
        return func(*args, **kwargs)
    name = getattr(func, "__name__", "a device call")
    if _quit_by is not None and time.monotonic() >= _quit_by:
        raise TimeoutError(f"Hardware Hub is quitting: {name} is not made")
    call = pool.submit(func, *args, **kwargs)
    if pool is _worker:
        _last = call
    loop, done = QEventLoop(), _Done()
    # Queued: a call that finished before the loop starts must still end it, from inside it.
    done.fired.connect(loop.quit, Qt.ConnectionType.QueuedConnection)
    call.add_done_callback(lambda _call: done.fired.emit())
    _waits += 1
    _cooling_waits += pool is _cooling
    try:
        loop.exec()
        if not call.done():
            # The application is quitting: it ended the loop before the call was done. A change
            # under way is still waited for, so that it is finished rather than dropped, but for
            # QUIT_WAIT_S in all and no longer: main() must reach the fans' hand-back even if a
            # device call hangs. One that is not done by then is left to its thread.
            if _quit_by is None:
                _quit_by = time.monotonic() + QUIT_WAIT_S
            wait([call], timeout=max(0.0, _quit_by - time.monotonic()))
            if not call.done():
                raise TimeoutError(f"{name} has not ended as Hardware Hub quits; not waited for any longer")
        return call.result()
    finally:
        _waits -= 1
        _cooling_waits -= pool is _cooling
