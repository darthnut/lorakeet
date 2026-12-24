"""stalls.py: a request running too long gets every thread's stack written out, rate-limited."""
import threading
import time

import stalls


def _fresh(tmp_path, monkeypatch):
    f = open(tmp_path / "stalls.log", "a", encoding="utf-8")  # noqa: SIM115
    monkeypatch.setattr(stalls, "_file", [f])
    monkeypatch.setattr(stalls, "_running", {})
    monkeypatch.setattr(stalls, "_last_dump", [0.0])
    return f


def test_dump_lists_running_requests_and_every_thread(tmp_path, monkeypatch):
    f = _fresh(tmp_path, monkeypatch)
    hold = threading.Event()

    def waiting_somewhere_recognisable():
        hold.wait(5)

    t = threading.Thread(target=waiting_somewhere_recognisable, name="worker-x")
    t.start()
    try:
        tok = stalls.begin("GET /api/messages")
        assert stalls.dump("test") is True
        assert stalls.dump("again") is False            # rate-limited
        assert stalls.dump("forced", force=True) is True
        stalls.end(tok)
    finally:
        hold.set()
        t.join()
    f.close()
    text = (tmp_path / "stalls.log").read_text(encoding="utf-8")
    assert "GET /api/messages" in text
    assert "worker-x" in text and "waiting_somewhere_recognisable" in text
    assert text.count("=====") == 2


def test_monitor_dumps_only_for_a_slow_request(tmp_path, monkeypatch):
    f = _fresh(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(stalls, "dump", lambda reason, force=False: calls.append(reason))
    monkeypatch.setattr(stalls, "STALL_S", 30)
    stalls._running[1] = (time.time() - 5, "GET /fast", "t1")

    def one_pass():   # the monitor's body, once
        monkeypatch.setattr(stalls.time, "sleep", lambda s: (_ for _ in ()).throw(SystemExit))
        try:
            stalls._monitor()
        except SystemExit:
            pass

    one_pass()
    assert calls == []
    stalls._running[2] = (time.time() - 45, "GET /slow", "t2")
    one_pass()
    assert len(calls) == 1 and "GET /slow" in calls[0]
    stalls.faulthandler.cancel_dump_traceback_later()
    f.close()
