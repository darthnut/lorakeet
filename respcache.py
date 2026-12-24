"""Analysis responses, kept and kept warm (web.py `Handler._cached`).

The Analytics and Visualizations pages ask for a dozen heavy analyses at once, each worked out from the log, and a
reload or a tab switch asked for them all again while the first answers were still being computed. Here each distinct
request (data folder + access level + this server's radio + path + query) is answered from one computation, and
requests arriving while it is being computed wait for it instead of starting their own.

Kept warm (`start`, run by the server): every analysis asked for in the last WARM_FOR_S is worked out again in the
background once its answer is REFRESH_AFTER_S old, one at a time (several at once in one Python process only finish
later together), resting REST times as long as each took (the desk's 30-day "All stations" pages kept a core 80% busy
without it), so opening a page that was open recently is instant. Its answers can then be up to MAX_AGE_S old (the
`Age` header says how old); past that a request works it out itself. Without the background thread (tests, the MCP
server's own process) answers are kept TTL_S. Any POST other than ingest (settings, renames, pairing...) empties the
kept answers so a change shows at once; the warm list stays, so they're worked out again straight away.

Only successful JSON answers are kept. Nothing per-user beyond the access level, which is part of the key.
"""
import logging
import threading
import time

log = logging.getLogger("meshdash")

TTL_S = 60              # kept this long when nothing keeps them warm
REFRESH_AFTER_S = 45    # warm: worked out again once this old ...
MAX_AGE_S = 300         # ... and served up to this old meanwhile
REST = 3                # warm: after each analysis, rest this many times as long as it took (<= 1/4 of a core)
WARM_FOR_S = 600        # warm: analyses asked for within this long
MAX_ENTRIES = 64        # a replay answer can be several MB; old entries go first
PATHS = ("/api/analytics", "/api/insights/")   # prefixes; CSV downloads excluded below
EXCLUDE = ("/api/analytics/node.csv",)

_lock = threading.Lock()
_entries = {}           # key -> (stored_at, code, body)
_inflight = {}          # key -> threading.Event, set when its computation finishes
_wanted = {}            # key -> (last asked for, produce): what the warm thread keeps current
_warming = [False]


def cacheable(path):
    return path.startswith(PATHS) and path not in EXCLUDE and not path.endswith(".csv")


def _max_age():
    return MAX_AGE_S if _warming[0] else TTL_S


def fetch(key, produce, now=time.time):
    """(code, body, age_s) for key: a stored answer young enough, else the one being computed by another request, else
    produce() -> (code, body) or None (not cacheable: nothing stored, returns None)."""
    with _lock:
        _wanted[key] = (now(), produce)
    while True:
        with _lock:
            hit = _entries.get(key)
            if hit and now() - hit[0] < _max_age():
                return hit[1], hit[2], now() - hit[0]
            ev = _inflight.get(key)
            if ev is None:
                ev = _inflight[key] = threading.Event()
                mine = True
            else:
                mine = False
        if not mine:
            ev.wait(timeout=600)
            with _lock:
                hit = _entries.get(key)
                if hit and now() - hit[0] < _max_age():
                    return hit[1], hit[2], now() - hit[0]
            continue        # it failed or wasn't cacheable: compute it ourselves (or wait for whoever does)
        out = _run(key, produce, ev, now)
        if not out or out[0] != 200:   # an error or a direct answer isn't kept, nor kept warm
            with _lock:
                _wanted.pop(key, None)
        return (out[0], out[1], 0.0) if out else None


def _run(key, produce, ev, now):
    """Work key out (we hold its in-flight event), keep a 200 answer, release the waiters."""
    try:
        out = produce()
        if out and out[0] == 200:
            with _lock:
                _entries[key] = (now(), out[0], out[1])
                _trim(now())
        return out
    finally:
        with _lock:
            _inflight.pop(key, None)
        ev.set()


def warm_once(now=time.time, rest=time.sleep):
    """Work out again, one at a time, the wanted answers that are missing or REFRESH_AFTER_S old (oldest first).
    Returns how many."""
    t = now()
    due = []
    with _lock:
        for key, (asked, produce) in list(_wanted.items()):
            if t - asked > WARM_FOR_S:
                del _wanted[key]
                continue
            hit = _entries.get(key)
            age = t - hit[0] if hit else float("inf")
            if age >= REFRESH_AFTER_S and key not in _inflight:
                due.append((-age, key, produce))
    done = 0
    for _age, key, produce in sorted(due, key=lambda d: d[0]):
        with _lock:
            if key in _inflight:
                continue
            ev = _inflight[key] = threading.Event()
        try:
            t0 = time.perf_counter()
            out = _run(key, produce, ev, now)
            done += 1
            rest(REST * (time.perf_counter() - t0))
            if not out or out[0] != 200:
                with _lock:
                    _wanted.pop(key, None)
        except Exception as e:  # noqa: BLE001 - a failing analysis stops being kept warm, the rest go on
            log.warning("keeping %s warm failed: %s", key[3] if len(key) > 3 else key, e)
            with _lock:
                _wanted.pop(key, None)
    return done


def start(every_s=2):
    """The server's warm thread."""
    _warming[0] = True

    def loop():
        while True:
            try:
                warm_once()
            except Exception as e:  # noqa: BLE001
                log.warning("keeping analyses warm: %s", e)
            time.sleep(every_s)
    threading.Thread(target=loop, daemon=True, name="warm").start()


def _trim(t):
    for k in [k for k, v in _entries.items() if t - v[0] >= MAX_AGE_S]:
        del _entries[k]
    while len(_entries) > MAX_ENTRIES:
        del _entries[min(_entries, key=lambda k: _entries[k][0])]


def clear():
    with _lock:
        _entries.clear()
