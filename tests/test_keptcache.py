"""keptcache.py: an expired answer is served at once and refreshed in the background, so uploads never wait for it."""
import sqlite3
import threading
import time

import keptcache


def _until(cond):
    end = time.time() + 5
    while not cond():
        assert time.time() < end, "timed out"
        time.sleep(0.005)


def _age(cache, key, seconds):
    cache._kept[key] = (time.time() - seconds, cache._kept[key][1])


class _Slow:
    """compute() that blocks until let go, counting its calls."""
    def __init__(self):
        self.calls, self.go, self.fail = 0, threading.Event(), False
        self.go.set()

    def __call__(self, _path):
        self.calls += 1
        n = self.calls
        assert self.go.wait(5)
        if self.fail:
            raise sqlite3.OperationalError("locked")
        return n


def test_an_expired_answer_is_served_while_the_next_is_worked_out():
    slow = _Slow()
    c = keptcache.KeptCache("t", slow, lambda: 0, 120)
    assert c.get("db") == 1 and c.get("db") == 1 and slow.calls == 1
    _age(c, "db", 200)
    slow.go.clear()                                   # the refresh hangs ...
    t0 = time.perf_counter()
    assert [c.get("db") for _ in range(20)] == [1] * 20
    assert time.perf_counter() - t0 < 1               # ... and nobody waits for it
    _until(lambda: slow.calls == 2)
    slow.go.set()
    _until(lambda: c.get("db") == 2)
    assert slow.calls == 2                            # twenty callers, one refresh


def test_a_fresh_answer_can_be_asked_for_without_holding_up_the_rest():
    slow = _Slow()
    c = keptcache.KeptCache("t", slow, lambda: 0, 120)
    c.get("db")
    _age(c, "db", 200)
    slow.go.clear()
    got = []
    t = threading.Thread(target=lambda: got.append(c.get("db", max_age=0)))   # alerts, checking a newcomer
    t.start()
    _until(lambda: slow.calls == 2)
    assert c.get("db") == 1                           # an upload meanwhile
    slow.go.set()
    t.join(5)
    assert got == [2]


def test_first_and_very_old_answers_are_waited_for_and_worked_out_once():
    slow = _Slow()
    c = keptcache.KeptCache("t", slow, lambda: 0, 120)
    slow.go.clear()
    got = []
    ts = [threading.Thread(target=lambda: got.append(c.get("db"))) for _ in range(5)]
    [t.start() for t in ts]
    _until(lambda: slow.calls == 1)
    slow.go.set()
    [t.join(5) for t in ts]
    assert got == [1] * 5
    _age(c, "db", keptcache.STALE_S + 1)
    assert c.get("db") == 2


def test_a_failed_refresh_keeps_the_last_answer():
    slow = _Slow()
    c = keptcache.KeptCache("t", slow, lambda: 0, 120)
    c.get("db")
    _age(c, "db", 200)
    slow.fail = True
    assert c.get("db") == 1
    _until(lambda: "db" in c._retry_at and not c._refreshing)
    assert c.get("db") == 1 and slow.calls == 2       # not tried again on every call
    c.clear()
    assert c.get("db") == 0                           # nothing kept and unreadable: empty


def test_databases_are_kept_apart():
    c = keptcache.KeptCache("t", lambda p: p.upper(), str, 120)
    assert c.get("a") == "A" and c.get("b") == "B" and c.get("a") == "A"
