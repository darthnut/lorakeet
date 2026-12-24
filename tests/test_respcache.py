"""respcache: one computation per distinct request per TTL, shared by requests arriving meanwhile."""
import threading
import time

import respcache


def setup_function():
    respcache.clear()


def test_concurrent_requests_share_one_computation():
    calls, gate = [], threading.Event()

    def produce():
        calls.append(1)
        gate.wait(5)
        return 200, b"{}"

    out = []
    ts = [threading.Thread(target=lambda: out.append(respcache.fetch("k", produce))) for _ in range(5)]
    for t in ts:
        t.start()
    time.sleep(0.2)
    gate.set()
    for t in ts:
        t.join(5)
    assert len(calls) == 1 and len(out) == 5 and all(o[1] == b"{}" for o in out)


def test_expires_and_clears():
    n = [0]

    def produce():
        n[0] += 1
        return 200, str(n[0]).encode()

    clock = [1000.0]
    assert respcache.fetch("k", produce, now=lambda: clock[0])[1] == b"1"
    clock[0] += respcache.TTL_S - 1
    got = respcache.fetch("k", produce, now=lambda: clock[0])
    assert got[1] == b"1" and got[2] == respcache.TTL_S - 1     # served from the cache, with its age
    clock[0] += 2
    assert respcache.fetch("k", produce, now=lambda: clock[0])[1] == b"2"
    respcache.clear()
    assert respcache.fetch("k", produce, now=lambda: clock[0])[1] == b"3"


def test_errors_and_non_json_are_not_kept():
    n = [0]

    def failing():
        n[0] += 1
        return 500, b"err"

    assert respcache.fetch("k", failing)[0] == 500
    assert respcache.fetch("k", failing)[0] == 500 and n[0] == 2
    assert respcache.fetch("x", lambda: None) is None


def test_what_is_cached():
    assert respcache.cacheable("/api/analytics") and respcache.cacheable("/api/analytics/topology")
    assert respcache.cacheable("/api/insights/estimates")
    assert not respcache.cacheable("/api/analytics/node.csv") and not respcache.cacheable("/api/packets/search")
    assert not respcache.cacheable("/api/status") and not respcache.cacheable("/api/analyticsx.csv")


def test_kept_warm_in_the_background(monkeypatch):
    monkeypatch.setattr(respcache, "_warming", [True])
    monkeypatch.setattr(respcache, "_wanted", {})
    n, clock = [0], [1000.0]

    def produce():
        n[0] += 1
        return 200, str(n[0]).encode()

    now = lambda: clock[0]  # noqa: E731
    assert respcache.fetch("k", produce, now=now)[1] == b"1"
    assert respcache.warm_once(now=now, rest=lambda s: None) == 0                 # still fresh
    clock[0] += respcache.REFRESH_AFTER_S
    assert respcache.warm_once(now=now, rest=lambda s: None) == 1                 # worked out again in the background ...
    got = respcache.fetch("k", produce, now=now)
    assert got[1] == b"2" and got[2] == 0 and n[0] == 2      # ... so the next request is answered at once
    clock[0] += respcache.WARM_FOR_S + 1
    assert respcache.warm_once(now=now, rest=lambda s: None) == 0 and "k" not in respcache._wanted   # nobody asked lately: dropped


def test_warm_answers_served_until_max_age(monkeypatch):
    monkeypatch.setattr(respcache, "_warming", [True])
    clock = [1000.0]
    respcache.fetch("k", lambda: (200, b"a"), now=lambda: clock[0])
    clock[0] += respcache.MAX_AGE_S - 1
    assert respcache.fetch("k", lambda: (200, b"b"), now=lambda: clock[0])[1] == b"a"
    clock[0] += 2
    assert respcache.fetch("k", lambda: (200, b"b"), now=lambda: clock[0])[1] == b"b"


def test_errors_are_not_kept_warm(monkeypatch):
    monkeypatch.setattr(respcache, "_wanted", {})
    respcache.fetch("bad", lambda: (500, b"err"))
    assert "bad" not in respcache._wanted


def test_warming_rests_between_analyses(monkeypatch):
    monkeypatch.setattr(respcache, "_wanted", {})
    clock, rests = [1000.0], []
    for k in ("a", "b"):
        respcache.fetch(k, lambda: (200, b"x"), now=lambda: clock[0])
    clock[0] += respcache.REFRESH_AFTER_S
    assert respcache.warm_once(now=lambda: clock[0], rest=rests.append) == 2
    assert len(rests) == 2 and all(r >= 0 for r in rests)
