"""Stall diagnostics: when the server stops making progress, write what every thread is doing to `stalls.log`.

Two triggers, because a stall can take two shapes:
- a request running longer than STALL_S while the rest of the process still runs (something it waits on): the
  monitor thread writes every thread's Python stack, at most once per DUMP_EVERY_S;
- the process itself stuck (no Python thread getting to run, e.g. a C call holding the interpreter lock): the
  monitor re-arms `faulthandler.dump_traceback_later` every CHECK_S, so if it misses FROZEN_S of heartbeats,
  faulthandler's own C thread writes the stacks anyway. The radio watchdog (link.py) asks for a dump too.

Only writes; never changes what the server does. Found needed 2026-12-17: the desk froze for 7-12 minutes several
times (radio logging stopped, requests waited up to 220 s) and the logs couldn't say why."""
import faulthandler
import logging
import sys
import threading
import time
import traceback

STALL_S = 30         # a request running this long gets the threads written out
DUMP_EVERY_S = 300   # at most one dump this often (a stall shows in many requests at once)
CHECK_S = 5
FROZEN_S = 90        # no heartbeat for this long = the process itself is stuck: faulthandler writes the stacks

log = logging.getLogger("meshdash.stalls")
_lock = threading.Lock()
_running = {}        # request id -> (start, path, thread name)
_last_dump = [0.0]
_file = [None]
_seq = [0]


def begin(path):
    with _lock:
        _seq[0] += 1
        _running[_seq[0]] = (time.time(), path[:200], threading.current_thread().name)
        return _seq[0]


def end(token):
    with _lock:
        _running.pop(token, None)


def stacks():
    """Every thread's current Python stack, as text."""
    names = {t.ident: t.name for t in threading.enumerate()}
    out = []
    for ident, frame in sys._current_frames().items():
        out.append(f"--- thread {names.get(ident, '?')} ({ident})\n" + "".join(traceback.format_stack(frame)))
    return "\n".join(out)


def dump(reason, force=False):
    """Write every thread's stack to stalls.log (rate-limited unless force). Returns True when written."""
    now = time.time()
    with _lock:
        if not force and now - _last_dump[0] < DUMP_EVERY_S:
            return False
        _last_dump[0] = now
        running = [f"  {now - t0:6.1f} s  {path}  ({name})" for t0, path, name in sorted(_running.values())]
    f = _file[0]
    if f is None:
        return False
    try:
        f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} {reason}\nrequests running:\n"
                + ("\n".join(running) or "  none") + "\n" + stacks() + "\n")
        f.flush()
    except Exception:  # noqa: BLE001 - diagnostics must never hurt the server
        return False
    log.warning("stall: %s; every thread's stack written to stalls.log", reason)
    return True


def _monitor():
    while True:
        try:
            faulthandler.dump_traceback_later(FROZEN_S, repeat=False, file=_file[0])  # re-armed: a heartbeat
            now = time.time()
            with _lock:
                slow = [(now - t0, path) for t0, path, _ in _running.values() if now - t0 > STALL_S]
            if slow:
                dt, path = max(slow)
                dump(f"request {path} running for {dt:.0f} s ({len(slow)} over {STALL_S} s)")
        except Exception:  # noqa: BLE001 - this loop must never die
            pass
        time.sleep(CHECK_S)


def start(path):
    """Open `path` for appending and start the monitor. Call once at start-up."""
    if _file[0] is not None:
        return
    _file[0] = open(path, "a", encoding="utf-8")  # noqa: SIM115 - kept open: faulthandler writes to its descriptor
    _file[0].write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} server started (faulthandler dumps below a "
                   f"'Timeout' line mean the whole process was stuck for {FROZEN_S} s)\n")
    _file[0].flush()
    threading.Thread(target=_monitor, daemon=True, name="stalls").start()
