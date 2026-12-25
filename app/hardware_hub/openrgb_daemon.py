# SPDX-License-Identifier: GPL-3.0-or-later
"""Hardware Hub — the local OpenRGB server: is it there, start it, stop it, restart it."""
import logging, os, subprocess, shutil, time

log = logging.getLogger(__name__)

PORT = 6742           # OpenRGB's SDK port
SETTLE_SAMPLES = 3    # a new server is ready when its device list stayed the same this many half seconds
RESTART_HOLD_S = 60   # a server that lists nothing is restarted at most this often
_SOCKET_TABLES = ("/proc/net/tcp", "/proc/net/tcp6")
_server = None        # the server this process started (Popen), so that it can be ended again
_restarted_at = None  # time.monotonic() of the last restart


def openrgb_server_installed() -> bool:
    return shutil.which("openrgb") is not None


def openrgb_server_running() -> bool:
    """Is something listening on the SDK port? Read from the kernel's socket table; no connection.

    Never connect just to look. OpenRGB 1.1 stops a connection's send thread without holding that
    thread's lock, so closing a connection while its send thread is still starting can leave the
    server deadlocked for good: it keeps listening and answers nobody. The look this function used
    to make (connect, close) did that on 2026-12-16, 17 minutes after the start, and GPU and RAM
    showed as not detected from then on. rgb_control tells such a server by its empty device list.
    """
    if not openrgb_server_installed():
        return False
    port = ":%04X" % PORT
    for table in _SOCKET_TABLES:
        try:
            with open(table) as rows:
                # columns: sl, local address:port, remote address:port, state (0A = listening), ...
                if any(row[1].endswith(port) and row[3] == "0A"
                       for row in map(str.split, list(rows)[1:]) if len(row) > 3):
                    return True
        except OSError:
            pass
    return False


def _device_list() -> str:
    """The server's device names as the CLI prints them ('' if it does not answer)."""
    try:
        return subprocess.run([shutil.which("openrgb") or "openrgb", "--nodetect", "--list-devices"],
                              capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def ensure_openrgb_daemon(wait_s: float = 10.0) -> bool:
    """Start the OpenRGB server unless something listens already; return once its device list has settled.

    Direct Popen (plain user, no polkit). The port opens at once, but the server goes on finding
    hardware for about 2 s (up to 0.73 s between two devices on this machine), and a list taken in
    that time is short. Blocks up to wait_s, so it belongs on the device worker, not the Qt thread.
    """
    global _server
    if not openrgb_server_installed():
        log.info("openrgb binary not found")
        return False
    if openrgb_server_running():
        return True
    try:
        env = os.environ.copy()
        env["QT_QPA_PLATFORM"] = "offscreen"
        _server = subprocess.Popen(
            [shutil.which("openrgb") or "openrgb", "--server", "--server-host", "127.0.0.1"],
            env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    except Exception as e:
        log.warning("Direct openrgb server start failed: %s", e)
        return False
    last, same = None, 0
    for half_second in range(1, int(wait_s * 2) + 1):
        if _server.poll() is not None:
            break
        time.sleep(0.5)
        now = _device_list() if openrgb_server_running() else ""
        same = same + 1 if now and now == last else 0
        last = now
        if same >= SETTLE_SAMPLES:
            log.info("OpenRGB daemon started directly: %d devices after %.1f s", len(now.splitlines()), half_second / 2)
            return True
    if openrgb_server_running():  # up, but it lists nothing (no RGB hardware here) or is still finding some
        log.warning("OpenRGB daemon listens, but its device list did not settle within %.0f s", wait_s)
        return True
    # No systemd fallback: a privileged service start can open a password dialog.
    log.warning("Could not start OpenRGB daemon")
    return False


def stop_openrgb_daemon(wait_s: float = 2.0) -> None:
    """End the server this process started: ask, then kill. Somebody else's server is left alone.

    A deadlocked server ignores being asked; left to systemd, the whole service stop then waits out
    its stop limit (90 s on 2026-12-21).
    """
    global _server
    proc, _server = _server, None
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(wait_s)
    except subprocess.TimeoutExpired:
        log.warning("OpenRGB daemon did not end when asked; killing it")
        proc.kill()
        try:
            proc.wait(wait_s)
        except subprocess.TimeoutExpired:
            log.error("OpenRGB daemon (pid %s) is still there after SIGKILL", proc.pid)


def restart_openrgb_daemon() -> bool:
    """For a server that listens but lists nothing (hung): end it and start a fresh one.

    Only a server this process started, and at most once per RESTART_HOLD_S.
    """
    global _restarted_at
    if _server is None or _server.poll() is not None:
        log.warning("The OpenRGB server on port %d lists no devices and was not started by Hardware Hub; "
                    "not restarting it", PORT)
        return False
    now = time.monotonic()
    if _restarted_at is not None and now - _restarted_at < RESTART_HOLD_S:
        return False
    _restarted_at = now
    log.warning("OpenRGB server listens but lists no devices; restarting it")
    stop_openrgb_daemon()
    for _ in range(20):  # the port is free a moment after the process is gone
        if not openrgb_server_running():
            break
        time.sleep(0.1)
    return ensure_openrgb_daemon()
