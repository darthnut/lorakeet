"""A traceroute left "pending" by a previous run can never finish: its timer died with the process, and the node's
page would show "waiting for a reply" forever. On start-up this Lorakeet times out its own radios' pending rows;
rows synced from another listening station are that station's to finish, and finished rows are left alone."""
import time

import mesh as mesh_mod
import store as store_mod

LOCAL = "!a0000001"


def test_pending_traceroutes_from_a_previous_run_are_timed_out_at_startup(tmp_path):
    st = store_mod.Store(tmp_path / "mesh.db")
    st.claim_station(LOCAL)
    now = time.time()
    st.insert("traceroutes", ts=now, target="!b0000002", status="pending", forward=None, back=None, done_ts=None)
    st.insert("traceroutes", ts=now - 60, target="!b0000007", status="pending", forward=None, back=None, done_ts=None,
              station=None)                  # logged before stations existed (untagged): ours too
    st.insert("traceroutes", ts=now, target="!b0000005", status="pending", forward=None, back=None, done_ts=None,
              station="!c0000003")           # synced from another listening station: not ours to time out
    st.insert("traceroutes", ts=now, target="!b0000006", status="ok", forward="[]", back=None, done_ts=now)
    mesh_mod.Mesh(st, None)                  # starting up
    rows = {r["target"]: r["status"] for r in st.query("SELECT target, status FROM traceroutes")}
    assert rows == {"!b0000002": "timed out", "!b0000007": "timed out", "!b0000005": "pending", "!b0000006": "ok"}
    st.close()
