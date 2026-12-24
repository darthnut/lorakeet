"""derived.db (derived.py): the analyses' intermediate data gives the same answers as working from mesh.db alone, keeps
itself current one batch at a time, and starts over when mesh.db is replaced or loses rows."""
import json
import sqlite3
import time

import pytest

import analytics
import derived
import graphmetrics
import linkhistory
import noise
import anomalies
import synth
import topology

# The combined view and the station that knows the relay: identical answers. (PI alone differs by design, below.)
SCOPES = (analytics.ALL_STATIONS, synth.HOME)


def _radio_reports(path, start, now):
    """Each station radio's own noise/receive/uptime reports (synth.py only writes deviceMetrics): a noisy spell, a
    restart, a MeshCore-style radio, the same report logged twice in one minute (the combined view drops one)."""
    db = sqlite3.connect(path)
    for k, ts in enumerate(range(int(start), int(now), 900)):
        data = {}
        for st, base in ((synth.HOME, -100), (synth.PI, -95)):
            nf = base + (9 if 40 <= k % 96 < 46 else 0)
            up = (k % 50) * 900 + 60
            data[st] = json.dumps({"noiseFloor": nf, "numPacketsRx": k * 10, "numPacketsRxBad": k, "uptimeSeconds": up})
            db.execute("INSERT INTO telemetry_full (ts, node, kind, station, data) VALUES (?, ?, 'localStats', ?, ?)",
                       (ts + (40 if st == synth.HOME else 0), st, st, data[st]))
        db.execute("INSERT INTO telemetry_full (ts, node, kind, station, data) VALUES (?, ?, 'localStats', ?, ?)",
                   (ts + 10, synth.HOME, synth.PI, data[synth.HOME]))   # PI logged HOME's report first, logged after it
        db.execute("INSERT INTO telemetry_full (ts, node, kind, station, data) VALUES (?, ?, 'meshcore_stats_radio', ?, ?)",
                   (ts + 5, synth.PI, synth.PI, json.dumps({"noise_floor": -120 if k < 3 else -97})))
    db.commit()
    db.close()


@pytest.fixture()
def mesh(tmp_path):
    path = tmp_path / "mesh.db"
    facts = synth.build(path)
    _radio_reports(path, facts["start"], facts["now"])
    analytics.HOME["id"] = synth.HOME
    return path, facts


def _without_derived(monkeypatch):
    monkeypatch.setattr(derived, "attach", lambda db, path: False)


def _same(f, path, monkeypatch, scopes=SCOPES):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)   # both runs at the same moment ("until", ages)
    with_d = [json.dumps(f(path, s), sort_keys=True, default=str) for s in scopes]
    with monkeypatch.context() as m:
        _without_derived(m)
        without = [json.dumps(f(path, s), sort_keys=True, default=str) for s in scopes]
    assert with_d == without


@pytest.mark.parametrize("f", [
    lambda p, s: analytics.compute(p, "24h", s, synth.describe),
    lambda p, s: topology.compute(p, "24h", s, synth.describe),
    lambda p, s: graphmetrics.compute(p, "24h", s, synth.describe),
    lambda p, s: linkhistory.history(p, "7d", s, synth.describe),
], ids=["analytics", "topology", "critical", "links"])
def test_same_answers_as_mesh_db_alone(mesh, monkeypatch, f):
    path, _ = mesh
    _same(f, path, monkeypatch)


@pytest.mark.parametrize("f", [
    lambda p, s: analytics.compute(p, "7d", s, synth.describe),
    lambda p, s: noise.report(p, "7d", s, synth.describe),
    lambda p, s: anomalies.detect(p, s, synth.describe),
], ids=["analytics", "noise", "anomalies"])
def test_hourly_and_radio_reports_same_in_every_scope(mesh, monkeypatch, f):
    """Logging hours and the radios' own readings (no relay bytes involved): identical for every station too."""
    path, _ = mesh
    _same(f, path, monkeypatch, SCOPES + (synth.PI,))


def test_radio_readings_kept(mesh):
    path, _ = mesh
    derived.refresh(path)
    d = sqlite3.connect(derived.path_for(path))
    assert d.execute("SELECT COUNT(*) FROM nrd GROUP BY dkey HAVING COUNT(*) > 1").fetchone()   # PI's copies of HOME's
    assert d.execute("SELECT COUNT(*) FROM nrd WHERE kind = 'meshcore_stats_radio' AND nf = -120").fetchone()[0] == 3
    assert d.execute("SELECT COUNT(DISTINCT station) FROM tele_hours").fetchone()[0] == 2
    d.close()


def test_relay_bytes_resolve_against_every_stations_radios(mesh, monkeypatch):
    """PI never logged the relay's identity or a link to it (HOME did). Scoped to PI alone, mesh.db can't say who
    relay byte 0xff is; derived.db resolves relay bytes once, against every station's radios, so it can."""
    path, _ = mesh
    edges = lambda: {(e["a"], e["b"]) for e in topology.compute(path, "24h", synth.PI, synth.describe)["edges"]}  # noqa: E731
    assert (synth.RELAY, synth.PI) in {tuple(sorted(k)) for k in edges()} or (synth.PI, synth.RELAY) in edges()
    with monkeypatch.context() as m:
        _without_derived(m)
        assert not any(synth.RELAY in k for k in edges())


def test_attached_and_scoped(mesh):
    path, f = mesh
    db = analytics._connect(path, analytics.ALL_STATIONS)
    try:
        assert derived.attached(db)
        assert db.execute("SELECT COUNT(*) FROM packets").fetchone()[0] == f["unique"]   # first copies, from d.cpackets
    finally:
        db.close()
    db = analytics._connect(path, synth.PI)
    try:
        assert {r[0] for r in db.execute("SELECT DISTINCT station FROM ev")} == {synth.PI}
    finally:
        db.close()


def test_relay_byte_resolved_and_receptions_mark_packets_counted(mesh):
    path, _ = mesh
    derived.refresh(path)
    d = sqlite3.connect(derived.path_for(path))
    assert {r[0] for r in d.execute("SELECT DISTINCT relayer FROM ev WHERE origin = 'rx' AND hops >= 1")} == {synth.RELAY}
    # every synthetic packet was also logged as a reception: none counts twice
    assert d.execute("SELECT COUNT(*) FROM ev WHERE origin = 'pkt' AND mined = 0").fetchone()[0] == 0
    # the direct link to the relay predates its receptions' window? it's a link of its own, not a reception
    assert d.execute("SELECT COUNT(*) FROM ev WHERE origin = 'link'").fetchone()[0] == 1


def _rows(path):
    d = sqlite3.connect(derived.path_for(path))
    try:
        return (d.execute("SELECT origin, src, station, ts, from_id, relayer, how, mined, ldup FROM ev ORDER BY origin, src").fetchall(),
                d.execute("SELECT key, rid FROM cpackets ORDER BY key").fetchall(),
                d.execute("SELECT * FROM tele_hours ORDER BY 1, 2, 3").fetchall(),
                d.execute("SELECT src, station, node, ts, kind, nf, bad, rx, up, dkey FROM nrd ORDER BY src").fetchall())
    finally:
        d.close()


def test_one_batch_at_a_time_equals_one_build(mesh, tmp_path):
    path, _ = mesh
    derived.refresh(path)
    whole = _rows(path)
    # the same log arriving in two parts, receptions later than their packets (a station's sync catching up)
    part = tmp_path / "part" / "mesh.db"
    part.parent.mkdir()
    src = sqlite3.connect(path)
    dst = sqlite3.connect(part)
    src.backup(dst)
    src.close()
    mid = dst.execute("SELECT MIN(ts) + (MAX(ts) - MIN(ts)) / 2 FROM packets").fetchone()[0]
    held = {}
    for t, cut in (("packets", mid), ("rx_hops", mid - 1800), ("telemetry_full", mid)):
        first = dst.execute(f"SELECT MIN(rowid) FROM {t} WHERE ts > ?", (cut,)).fetchone()[0]
        held[t] = first
        dst.execute(f"DELETE FROM {t} WHERE rowid >= ?", (first,))
    dst.commit()
    derived.refresh(part)
    dst.execute("ATTACH ? AS f", (str(path),))
    for t, first in held.items():
        cols = ", ".join(r[1] for r in dst.execute(f"PRAGMA main.table_info({t})"))
        dst.execute(f"INSERT INTO {t} (rowid, {cols}) SELECT rowid, * FROM f.{t} WHERE rowid >= ?", (first,))
    dst.commit()
    dst.close()
    assert derived.refresh(part) > 0
    assert _rows(part) == whole
    assert derived.refresh(part) == 0    # nothing new


def test_starts_over_when_rows_go(mesh):
    path, f = mesh
    derived.refresh(path)
    db = sqlite3.connect(path)
    db.execute("DELETE FROM packets WHERE station = ?", (synth.PI,))   # forgetting a station's data
    db.execute("DELETE FROM rx_hops WHERE station = ?", (synth.PI,))
    db.commit()
    db.close()
    derived.refresh(path)
    d = sqlite3.connect(derived.path_for(path))
    assert d.execute("SELECT COUNT(*) FROM ev WHERE station = ?", (synth.PI,)).fetchone()[0] == 0
    assert d.execute("SELECT COUNT(*) FROM cpackets").fetchone()[0] == f["home_packets"]


def test_unwritable_falls_back_to_mesh_db(mesh, monkeypatch):
    path, f = mesh

    def broken(p):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(derived, "refresh", broken)
    monkeypatch.setattr(derived, "_last", {})
    db = analytics._connect(path, analytics.ALL_STATIONS)
    try:
        assert not derived.attached(db)
        assert db.execute("SELECT COUNT(*) FROM packets").fetchone()[0] == f["unique"]
    finally:
        db.close()
