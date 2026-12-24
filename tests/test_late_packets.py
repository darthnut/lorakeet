"""Late packets (derived.py `late`): a radio's stored copies of old packets are left out of the analyses, and real
receptions it handed over late are counted when they were heard. The log itself is never changed."""
import json
import sqlite3

import pytest

import analytics
import derived
import synth

PHONE = "!c0000003"            # a phone station; its radio's clock runs CLOCK s behind the phone's
CLOCK = 3600
OTHERS = ["!d000%04x" % i for i in range(1, 40)]


def _pkt(db, ts, frm, rxt, rssi=-90, pid=None, port="TEXT_MESSAGE_APP"):
    raw = {"from": frm, "id": pid, "rxTime": rxt, "rxSnr": 5.0, "decoded": {"portnum": port}}
    if rssi is not None:
        raw["rxRssi"] = rssi
    db.execute("INSERT INTO packets (ts, from_id, to_id, portnum, station, snr, rssi, hops, pkt_id, raw) "
               "VALUES (?, ?, '^all', ?, ?, 5.0, ?, 0, ?, ?)", (ts, frm, port, PHONE, rssi, pid, json.dumps(raw)))


@pytest.fixture()
def mesh(tmp_path):
    path = tmp_path / "mesh.db"
    facts = synth.build(path)
    analytics.HOME["id"] = synth.HOME
    t0 = facts["now"] - 6 * 3600
    db = sqlite3.connect(path)
    pid = 1000
    # live: one packet a minute for an hour (rxTime = the radio's clock: CLOCK s behind)
    for i in range(60):
        pid += 1
        _pkt(db, t0 + 60 * i, OTHERS[i % 10], t0 + 60 * i - CLOCK, pid=pid)
    # a reconnect after two hours away: 20 real receptions the radio held, handed over within 10 s
    back = t0 + 3 * 3600
    for i in range(20):
        pid += 1
        _pkt(db, back + i * 0.5, OTHERS[10 + i], back - 7000 + i * 300 - CLOCK, pid=pid)
    # ...and 8 stored copies (no RSSI, days old), each with the telemetry it carries, logged with the same ts
    for i in range(8):
        pid += 1
        ts = back + 11 + i * 0.25
        _pkt(db, ts, OTHERS[30 + i], back - 5 * 86400 - i * 600 - CLOCK, rssi=None, pid=pid, port="TELEMETRY_APP")
        db.execute("INSERT INTO telemetry_full (ts, node, kind, station, data) VALUES (?, ?, 'deviceMetrics', ?, ?)",
                   (ts, OTHERS[30 + i], PHONE, json.dumps({"batteryLevel": 50})))
    # then live again, but the radio's clock is a day further behind: rows that only LOOK late, at the live pace
    for i in range(30):
        pid += 1
        ts = back + 60 + 60 * i
        _pkt(db, ts, OTHERS[i % 10], ts - CLOCK - 86400, pid=pid)
    db.commit()
    db.close()
    return path, back


def _late(path):
    d = sqlite3.connect(derived.path_for(path))
    try:
        return d.execute("SELECT rid, ts, heard, stored FROM late ORDER BY rid").fetchall()
    finally:
        d.close()


def test_stored_and_held_found_clock_errors_not(mesh):
    path, back = mesh
    derived.refresh(path)
    rows = _late(path)
    assert sum(r[3] for r in rows) == 8                       # every stored copy
    held = [r for r in rows if not r[3]]
    assert len(held) == 20                                    # every held reception, and no clock-error row
    first = min(held, key=lambda r: r[0])
    assert first[2] == pytest.approx(back - 7000)             # heard: its rxTime with the clock offset taken out


def test_analyses_skip_stored_and_place_held(mesh):
    path, back = mesh
    db = analytics._connect(path, PHONE)
    try:
        n = db.execute("SELECT COUNT(*) FROM packets").fetchone()[0]
        assert n == 60 + 20 + 30                               # the stored copies are gone
        assert db.execute("SELECT COUNT(*) FROM packets WHERE ts < ?", (back - 3600,)).fetchone()[0] == 60 + 12
        assert db.execute("SELECT COUNT(*) FROM lpackets WHERE ts BETWEEN ? AND ?", (back, back + 12)).fetchone()[0] == 20
        assert db.execute("SELECT COUNT(*) FROM telemetry_full WHERE kind = 'deviceMetrics' AND station = ?",
                          (PHONE,)).fetchone()[0] == 0           # what the stored copies carried
    finally:
        db.close()
    log = sqlite3.connect(path)   # the log keeps everything
    assert log.execute("SELECT COUNT(*) FROM packets WHERE station = ?", (PHONE,)).fetchone()[0] == 118
    log.close()


def test_combined_view_skips_stored(mesh):
    path, back = mesh
    db = analytics._connect(path, analytics.ALL_STATIONS)
    try:
        assert db.execute("SELECT COUNT(*) FROM packets WHERE station = ? AND portnum = 'TELEMETRY_APP'",
                          (PHONE,)).fetchone()[0] == 0
        held = db.execute("SELECT MIN(ts) FROM packets WHERE station = ? AND ts BETWEEN ? AND ?",
                          (PHONE, back - 8000, back - 6000)).fetchone()[0]
        assert held == pytest.approx(back - 7000)
    finally:
        db.close()


def test_a_burst_split_between_refreshes(mesh, tmp_path):
    path, back = mesh
    derived.refresh(path)
    whole = _late(path)
    part = tmp_path / "part" / "mesh.db"
    part.parent.mkdir()
    src, dst = sqlite3.connect(path), sqlite3.connect(part)
    src.backup(dst)
    src.close()
    cut = dst.execute("SELECT MIN(rowid) FROM packets WHERE station = ? AND ts > ?", (PHONE, back + 5)).fetchone()[0]
    dst.execute("DELETE FROM packets WHERE rowid >= ?", (cut,))
    dst.commit()
    derived.refresh(part)
    dst.execute("ATTACH ? AS f", (str(path),))
    cols = ", ".join(r[1] for r in dst.execute("PRAGMA main.table_info(packets)"))
    dst.execute(f"INSERT INTO packets (rowid, {cols}) SELECT rowid, * FROM f.packets WHERE rowid >= ?", (cut,))
    dst.commit()
    dst.close()
    derived.refresh(part)
    assert _late(part) == whole
