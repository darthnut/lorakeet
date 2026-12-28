"""Traceroute requests ask for acknowledgement (want_ack), as the Meshtastic firmware's own traceroute does: the
mesh retries a unicast until one is heard, and the radio reports MAX_RETRANSMIT if none is. The dashboard waits a
fixed minute for a reply, whatever the hop limit (it was 30 s per allowed hop: 90 seconds to 3.5 minutes)."""
import types

import pytest
from meshtastic.protobuf import portnums_pb2

import mesh as mesh_mod
import store as store_mod

LOCAL, TARGET = "!a0000001", "!b0000002"


class FakeIface:
    """Just what traceroute touches: sendData (records the call) and the hop limit from the radio's config."""
    def __init__(self, hop_limit=3):
        self.localNode = types.SimpleNamespace(localConfig=types.SimpleNamespace(
            lora=types.SimpleNamespace(hop_limit=hop_limit)))
        self.nodes, self.sent = {}, None

    def sendData(self, data, **kw):
        self.sent = kw
        return types.SimpleNamespace(id=4242)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """A Mesh with a fake radio. threading.Timer only records its delay and callback, so tests don't wait on a clock."""
    timers = []

    def timer(delay, fn):
        timers.append((delay, fn))
        return types.SimpleNamespace(start=lambda: None)

    monkeypatch.setattr(mesh_mod.threading, "Timer", timer)
    st = store_mod.Store(tmp_path / "mesh.db")
    m = mesh_mod.Mesh(st, None)
    m.connected, m.iface, m.local_id = True, FakeIface(), LOCAL
    m.broadcast = lambda *a, **k: None
    yield m, timers
    st.close()


def status(m):
    return m.store.query("SELECT status FROM traceroutes")[0]["status"]


def test_a_traceroute_asks_for_acknowledgement_and_waits_a_minute(setup):
    m, timers = setup
    r = m.traceroute(TARGET, origin="manual")
    sent = m.iface.sent
    assert sent["portNum"] == portnums_pb2.PortNum.TRACEROUTE_APP and sent["wantResponse"] is True
    assert sent["wantAck"] is True          # reliable delivery, as the firmware's own traceroute sends it
    assert r["status"] == "pending" and r["timeout"] == mesh_mod.TRACEROUTE_TIMEOUT_S == 60
    assert [d for d, _ in timers] == [60]   # a fixed minute, not 30 s per hop (90 s at hop limit 3)
    row = m.store.query("SELECT * FROM traceroutes")[0]
    assert m._trace_json(row)["timeout"] == 60   # carried to the page, so a reload shows the same wait
    timers[0][1]()                          # the timer fires: no reply arrived
    assert status(m) == "timed out"


def test_the_wait_does_not_grow_with_the_hop_limit(setup):
    m, timers = setup
    m.iface.localNode.localConfig.lora.hop_limit = 7
    m.iface.nodes = {TARGET: {"hopsAway": 6}}
    r = m.traceroute(TARGET)
    assert r["hopLimit"] == 7 and m.iface.sent["hopLimit"] == 7
    assert [d for d, _ in timers] == [60]   # was 30 * 7 = 210 s


def test_a_max_retransmit_nak_ends_the_traceroute_at_once(setup):
    # With want_ack the radio reports a request it couldn't get acknowledged; no need to sit out the timer.
    m, _ = setup
    m.traceroute(TARGET)
    m.iface.sent["onResponse"]({"decoded": {"portnum": "ROUTING_APP", "routing": {"errorReason": "MAX_RETRANSMIT"}}})
    assert status(m) == "failed: max retransmit"
