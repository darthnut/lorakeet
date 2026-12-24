"""derived.db: intermediate data the analyses share, worked out once from mesh.db and kept up to date.

mesh.db stays the log, untouched. This file sits next to it, can be deleted at any time (it is rebuilt), and is never
backed up, synced or published. Before it, every analysis request rebuilt the same pieces from the whole log: the
combined view's first copy of each packet (~0.9 s per request at 246k packets), which radio a relay byte stands for
(~0.2 s, five to seven times per request), and every link observation (~2 s); the Analytics page makes ten requests.

Tables:
  cpackets  the combined view's packets: the first copy (by time) of each (sender, packet id), packets from another
            station's own radio and phone-log imports left out (analytics._COMBINED's rules), node numbers mapped
            through the firmware 2.8 aliases. `rid` = the packet's rowid in mesh.db.
  ev        link evidence, one row per source row: every rx_hops reception (origin 'rx'), every relayed packet from
            the packets table (origin 'pkt'), every links row (origin 'link'). The relay byte is resolved WHEN THE ROW
            IS ADDED, against every radio known then (topology.relay_resolver's rules, all stations' radios), and kept:
            a radio flashed later with the same last byte doesn't change it. `mined` = a packet/link observation
            that a reception at the same station already counts (topology's old `mined()` check); `ldup` = a links
            row the combined view drops (same a, b, source, SNR within a 2-minute bucket as an earlier one).
  late      packets that reached the log well after their radio heard them (`_add_late`): `heard` = when the radio
            heard it (its rxTime, corrected for that station radio's clock), `stored` = 1 for a radio's STORED copy
            (firmware 2.8 hands a phone the last packet it kept per radio at every connect: old rxTime, no RSSI, a new
            packet id each time). Analyses leave stored copies out and place the other late packets at `heard`.
  known, nbr, first   the relay resolver's inputs (radios ever heard; each station's measured neighbours) and when
            each radio was first heard (linkhistory.first_heard).

`refresh(db_path)` reads only rows added since the last call; it starts over when mesh.db was replaced or had rows
deleted, or the 2.8 aliases, the set of stations or this file's layout changed. analytics._connect calls it and
attaches the file read-only, so every analysis sees it scoped like the other tables (TEMP view `ev`).
"""
import hashlib
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path

import radioid
from analytics import resolve_relay

log = logging.getLogger("meshdash")

VERSION = 6
LATE_S = 600          # logged this long after the radio heard it (clock offset taken out): a late packet
LAG_WINDOW = 50       # each station's recent live lags (RSSI present) its clock offset is read from
LAG_PCT = 0.1         # the offset = this low percentile of them: a delay only ever adds to a lag
BURST_S = 10          # a backlog arrives in one go: neighbouring rows logged within this of each other...
BURST_TOL_S = 30      # ...while their radio times are spread out by more than this (a clock error keeps pace)
MEASURED = ("direct", "traceroute", "neighborinfo")
SOURCES = ("node_info", "links", "packets", "rx_hops", "telemetry_full")
NOISE_KINDS = ("localStats", "meshcore_stats_radio", "meshcore_stats_packets", "meshcore_stats_core")
LINK_BUCKET_S = 120   # the combined view's links de-duplication bucket (analytics._COMBINED)

_glock = threading.Lock()
_locks = {}           # derived path -> lock: one refresh at a time per file
_last = {}            # derived path -> mesh.db's file signature when attach() last refreshed it

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS known (node TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS nbr (station TEXT, node TEXT, PRIMARY KEY (station, node)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS first (node TEXT PRIMARY KEY, ts REAL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ev (
    id INTEGER PRIMARY KEY, origin TEXT NOT NULL, src INTEGER NOT NULL, station TEXT, ts REAL,
    from_id TEXT, hops INTEGER, relay INTEGER, pkt_id INTEGER, snr REAL, relayer TEXT, how TEXT,
    a TEXT, b TEXT, source TEXT, mined INTEGER NOT NULL DEFAULT 0, ldup INTEGER NOT NULL DEFAULT 0, lkey TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS ev_src ON ev(origin, src);
CREATE INDEX IF NOT EXISTS ev_ts ON ev(ts);
CREATE INDEX IF NOT EXISTS ev_station_ts ON ev(station, ts);
CREATE INDEX IF NOT EXISTS ev_rx_pkt ON ev(from_id, station, pkt_id) WHERE origin = 'rx';
CREATE INDEX IF NOT EXISTS ev_rx_time ON ev(from_id, station, hops, ts) WHERE origin = 'rx';
CREATE INDEX IF NOT EXISTS ev_pkt ON ev(from_id, station, hops, ts) WHERE origin = 'pkt';
CREATE INDEX IF NOT EXISTS ev_pkt_id ON ev(from_id, station, pkt_id) WHERE origin = 'pkt';
CREATE INDEX IF NOT EXISTS ev_lkey ON ev(lkey) WHERE origin = 'link';
CREATE TABLE IF NOT EXISTS tele_hours (station TEXT, node TEXT, hour TEXT, max_ts REAL,
    PRIMARY KEY (station, node, hour)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS nrd (id INTEGER PRIMARY KEY, src INTEGER UNIQUE, station TEXT, node TEXT, ts REAL, kind TEXT,
    nf REAL, bad INTEGER, rx INTEGER, up INTEGER, dkey TEXT);
CREATE INDEX IF NOT EXISTS nrd_node_ts ON nrd(node, ts);
CREATE INDEX IF NOT EXISTS nrd_dkey ON nrd(dkey, ts);
CREATE INDEX IF NOT EXISTS ev_link_from ON ev(from_id, b, ts) WHERE origin = 'link';
CREATE TABLE IF NOT EXISTS late (rid INTEGER PRIMARY KEY, station TEXT, from_id TEXT, ts REAL, heard REAL,
    stored INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS late_station_heard ON late(station, heard) WHERE stored = 0;
CREATE INDEX IF NOT EXISTS late_station_ts ON late(station, ts) WHERE stored = 1;
"""


def path_for(db_path):
    return Path(db_path).with_name("derived.db")


def _lock(p):
    with _glock:
        return _locks.setdefault(str(p), threading.Lock())


def attach(db, db_path):
    """Refresh derived.db and attach it read-only to an analysis connection as `d`. False (nothing attached) if it
    can't be built: the analyses then work from mesh.db alone, as before."""
    try:
        key, sig = str(path_for(db_path)), _signature(db_path)
        if _last.get(key) != sig or not path_for(db_path).exists():
            refresh(db_path)
            _last[key] = sig
        db.execute("ATTACH DATABASE ? AS d", (f"file:{path_for(db_path).as_posix()}?mode=ro",))
        return True
    except (sqlite3.Error, OSError) as e:
        log.warning("derived data unavailable (%s): analysing mesh.db directly", e)
        return False


def _signature(db_path):
    """mesh.db and its WAL's size and modification time: unchanged = nothing new to read (every write touches one)."""
    out = []
    for p in (Path(db_path), Path(f"{db_path}-wal")):
        try:
            st = p.stat()
            out.append((st.st_size, st.st_mtime_ns))
        except OSError:
            out.append(None)
    return tuple(out)


BACKGROUND_S = 30   # the server's refresher: requests then find it current and only check (derived.attach)


def start(db_path):
    """Keep derived.db current from a background thread (the server, unless it's a collector station: a station's
    pages are rarely opened, and a request refreshes it then anyway). Builds it at once on first start."""
    def loop():
        failed = None
        while True:
            try:
                refresh(db_path)
                _last[str(path_for(db_path))] = _signature(db_path)
                failed = None
            except Exception as e:  # noqa: BLE001 - keep trying; requests fall back to mesh.db alone
                if str(e) != failed:
                    log.warning("derived data: refresh failed: %s", e)
                failed = str(e)
            time.sleep(BACKGROUND_S)
    threading.Thread(target=loop, daemon=True, name="derived").start()


def attached(db):
    return any(r[1] == "d" for r in db.execute("PRAGMA database_list"))


def refresh(db_path):
    """Bring derived.db up to date with mesh.db. Returns the number of source rows read."""
    dp = path_for(db_path)
    with _lock(dp):
        src = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True, timeout=30)
        dst = sqlite3.connect(f"file:{dp.as_posix()}", uri=True, timeout=30)
        try:
            dst.execute("PRAGMA journal_mode=WAL")
            dst.execute("PRAGMA synchronous=NORMAL")
            return _refresh(src, dst, db_path)
        finally:
            src.close()
            dst.close()


def _meta(dst):
    return {k: json.loads(v) for k, v in dst.execute("SELECT k, v FROM meta")}


def _cols(db, t):
    return [r[1] for r in db.execute(f"PRAGMA main.table_info({t})")]


def _refresh(src, dst, db_path):
    import nodeids
    tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not set(SOURCES) <= tables:
        return 0
    aliases = nodeids.info(db_path)["aliases"]
    m = lambda n: aliases.get(n, n)  # noqa: E731
    stations = sorted({m(r[0]) for r in src.execute("SELECT DISTINCT station FROM packets WHERE station IS NOT NULL")})
    pcols = _cols(src, "packets")
    want = {"version": VERSION, "aliases": sorted(aliases.items()), "stations": stations, "pcols": pcols}
    want = json.loads(json.dumps(want))   # compared with what meta gives back (tuples come back as lists)

    dst.executescript(SCHEMA)
    have = _meta(dst)
    fresh = any(have.get(k) != v for k, v in want.items()) or not _bookmarks_hold(src, have)
    if fresh:
        _wipe(dst, pcols)
        have = {}
    elif not dst.execute("SELECT 1 FROM sqlite_master WHERE name = 'cpackets'").fetchone():
        _make_cpackets(dst, pcols)
    dst.commit()   # ATTACH (below) can't happen inside a transaction

    marks = {t: have.get(f"mark:{t}", [0, 0, None]) for t in SOURCES}   # [last rowid read, rows up to it, its ts]
    hi = {t: src.execute(f"SELECT COALESCE(MAX(rowid), 0) FROM main.{t}").fetchone()[0] for t in SOURCES}
    if all(hi[t] == marks[t][0] for t in SOURCES) and not fresh:
        return 0
    src.row_factory = sqlite3.Row
    rows = {t: [dict(r) for r in src.execute(
        f"SELECT rowid AS rowid, {READ[t]} FROM main.{t} WHERE rowid > ? AND rowid <= ?"
        + (f" AND {FILTER[t]}" if t in FILTER else "") + " ORDER BY rowid", (marks[t][0], hi[t]))] for t in SOURCES}
    src.row_factory = None
    n_new = sum(len(v) for v in rows.values())

    dst.execute("ATTACH DATABASE ? AS s", (f"file:{Path(db_path).as_posix()}?mode=ro",))
    try:
        with dst:
            late = _add_late(dst, rows["packets"], m, have.get("late") or {})
            _update_inputs(dst, rows, m, late)
            _update_cpackets(dst, marks["packets"][0], pcols, aliases, stations)
            resolve = _resolver(dst, aliases)
            _add_rx(dst, rows["rx_hops"], m, resolve, initial=fresh)
            _add_pkt(dst, rows["packets"], m, resolve, late)
            _add_links(dst, rows["links"], m)
            _add_tele(dst, rows["telemetry_full"], m)
            for k, v in want.items():
                dst.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (k, json.dumps(v)))
            for t in SOURCES:
                if hi[t] != marks[t][0]:
                    marks[t] = [hi[t], src.execute(f"SELECT COUNT(*) FROM main.{t} WHERE rowid <= ?", (hi[t],)).fetchone()[0],
                                src.execute(f"SELECT ts FROM main.{t} WHERE rowid = ?", (hi[t],)).fetchone()[0]]
                dst.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"mark:{t}", json.dumps(marks[t])))
    finally:
        dst.execute("DETACH DATABASE s")
    if fresh:
        log.info("derived data built: %d source rows", n_new)
    return n_new


def _bookmarks_hold(src, have):
    """The rows already read are all still there, unchanged at the bookmark: not a replaced mesh.db (the demo rebuilds
    its own) and nothing deleted (forgetting a peer's data)."""
    for t in SOURCES:
        last, count, ts = have.get(f"mark:{t}", [0, 0, None])
        if not last:
            continue
        row = src.execute(f"SELECT ts FROM main.{t} WHERE rowid = ?", (last,)).fetchone()
        if not row or row[0] != ts:
            return False
        if src.execute(f"SELECT COUNT(*) FROM main.{t} WHERE rowid <= ?", (last,)).fetchone()[0] != count:
            return False
    return True


def _wipe(dst, pcols):
    for t in ("ev", "known", "nbr", "first", "cpackets", "meta", "tele_hours", "nrd", "late"):
        dst.execute(f"DELETE FROM {t}" if t != "cpackets" else "DROP TABLE IF EXISTS cpackets")
    _make_cpackets(dst, pcols)


def _make_cpackets(dst, pcols):
    cols = ", ".join(pcols)
    dst.execute(f"CREATE TABLE cpackets (key TEXT PRIMARY KEY, rid INTEGER NOT NULL, {cols})")
    dst.execute("CREATE INDEX cpackets_rid ON cpackets(rid)")
    dst.execute("CREATE INDEX cpackets_ts ON cpackets(ts)")
    dst.execute("CREATE INDEX cpackets_from ON cpackets(from_id, ts)")


def _add_late(dst, rows, m, state):
    """Packets logged more than LATE_S after their radio heard them, handed over in a backlog. A radio's clock can be
    off (the desk's ran months behind for six weeks; a Pi's sat exactly a day off), so each station's offset is read
    from its recent LIVE packets (RSSI present: a stored copy has none): a low percentile of their lags, since a delay
    only adds. A backlog arrives as a burst: rows logged seconds apart whose radio times are far apart. A clock that
    jumps makes rows that only LOOK late, arriving at the live pace, so a candidate counts only next to another
    (logged within BURST_S) whose gap in logged time and gap in radio time differ by more than BURST_TOL_S. Two kinds:
    a real reception the radio held while no client was connected (heard = rxTime + offset), and a stored copy (no
    RSSI: firmware 2.8's last packet per radio, resent at every connect). Own packets don't count.
    `state` (meta 'late': per station its recent live lags and its last candidate) carries over between refreshes.
    Returns rowid -> (heard, stored)."""
    cands = {}
    for r in rows:
        rxt, ts = r.get("rxt"), r["ts"]
        frm, st = m(r["from_id"]), m(r["station"])
        if not isinstance(rxt, (int, float)) or isinstance(rxt, bool) or ts is None or frm == st or rxt <= 0:
            continue
        s = state.setdefault(st, {"win": [], "last": None})
        lag, win = ts - rxt, s["win"]
        off = sorted(win)[int(len(win) * LAG_PCT)] if win else 0.0
        if lag - off > LATE_S:
            cands.setdefault(st, []).append([r["rowid"], frm, ts, rxt, off, 1 if r["rssi"] is None else 0])
        if r["rssi"] is not None:
            win.append(lag)
            del win[:-LAG_WINDOW]
    out, ins = {}, []

    def burst(a, b):
        return abs(a[2] - b[2]) <= BURST_S and abs((a[2] - b[2]) - (a[3] - b[3])) > BURST_TOL_S
    for st, cs in cands.items():
        prev = state[st]["last"]   # the last candidate of the previous refresh: a burst can straddle two
        for i, c in enumerate(cs):
            p = cs[i - 1] if i else prev
            n = cs[i + 1] if i + 1 < len(cs) else None
            if (p and burst(c, p)) or (n and burst(c, n)):
                out[c[0]] = (c[3] + c[4], c[5])
                ins.append((c[0], st, c[1], c[2], *out[c[0]]))
                if p is prev and prev and len(prev) > 6 and not prev[6]:   # it waited for this one
                    ins.append((prev[0], st, prev[1], prev[2], prev[3] + prev[4], prev[5]))
                    prev[6] = 1
        last = cs[-1] + [1 if cs[-1][0] in out else 0]
        state[st]["last"] = last
    dst.executemany("INSERT OR REPLACE INTO late VALUES (?, ?, ?, ?, ?, ?)", ins)
    dst.execute("INSERT OR REPLACE INTO meta VALUES ('late', ?)", (json.dumps(state),))
    return out


def _update_inputs(dst, rows, m, late=None):
    """known radios, each station's measured neighbours, first heard (raw numbers, as linkhistory.first_heard)."""
    known, nbr, first = set(), set(), {}

    def seen(n, ts):
        if n and ts is not None and ts < first.get(n, float("inf")):
            first[n] = ts
    for r in rows["node_info"]:
        known.add(m(r["node"]))
        seen(r["node"], r["ts"])
    for r in rows["links"]:
        known.update((m(r["a"]), m(r["b"])))
        seen(r["a"], r["ts"])
        seen(r["b"], r["ts"])
        if r["source"] in MEASURED:
            nbr.update({(m(r["b"]), m(r["a"])), (m(r["a"]), m(r["b"]))})
    late = late or {}
    for r in rows["packets"]:
        known.add(m(r["from_id"]))
        h, stored = late.get(r["rowid"], (r["ts"], 0))
        if not stored:
            seen(r["from_id"], h)
    dst.executemany("INSERT OR IGNORE INTO known VALUES (?)", [(n,) for n in known if n])
    dst.executemany("INSERT OR IGNORE INTO nbr VALUES (?, ?)", [p for p in nbr if p[0] and p[1]])
    dst.executemany("INSERT INTO first VALUES (?, ?) ON CONFLICT(node) DO UPDATE SET ts = MIN(ts, excluded.ts)",
                    list(first.items()))


def _update_cpackets(dst, after, pcols, aliases, stations):
    """First copy (by time) of each packet for the combined view, packets after rowid `after` (analytics._COMBINED's
    rules: other stations' own radios and phone-log imports out; a packet without an id is its own). Done in SQL over
    the attached mesh.db (`s`): it carries the raw JSON, which needn't pass through Python."""
    dst.execute("CREATE TEMP TABLE IF NOT EXISTS _alias (old TEXT PRIMARY KEY, new TEXT NOT NULL) WITHOUT ROWID")
    dst.execute("DELETE FROM _alias")
    dst.executemany("INSERT INTO _alias VALUES (?, ?)", aliases.items())
    dst.execute("CREATE TEMP TABLE IF NOT EXISTS _st (id TEXT PRIMARY KEY) WITHOUT ROWID")
    dst.execute("DELETE FROM _st")
    dst.executemany("INSERT INTO _st VALUES (?)", [(x,) for x in stations])
    m = lambda c: f"COALESCE((SELECT new FROM _alias WHERE old = p.{c}), p.{c})"  # noqa: E731
    sel = ", ".join(m(c) if c in ("from_id", "to_id", "station") else "COALESCE(l.heard, p.ts)" if c == "ts"
                    else f"p.{c}" for c in pcols)
    upd = ", ".join(f"{c} = excluded.{c}" for c in ["rid", *pcols])
    dst.execute(f"""INSERT INTO cpackets (key, rid, {', '.join(pcols)})
        SELECT CASE WHEN p.pkt_id IS NULL THEN 'r' || p.rowid ELSE COALESCE({m('from_id')}, '') || ':' || p.pkt_id END,
               p.rowid, {sel}
        FROM s.packets p LEFT JOIN late l ON l.rid = p.rowid
        WHERE p.rowid > ? AND l.stored IS NOT 1 AND NOT (p.pkt_id IS NULL AND p.raw LIKE '{{"import"%')
          AND NOT (p.from_id IS NOT NULL AND {m('from_id')} IN (SELECT id FROM _st) AND {m('from_id')} != {m('station')})
        ORDER BY p.rowid
        ON CONFLICT(key) DO UPDATE SET {upd} WHERE excluded.ts < cpackets.ts""", (after,))
    # (a late packet counts at `heard`, so its first copy is the one heard first; stored copies never count)


def _resolver(dst, aliases):
    """(relay byte, station) -> (radio or None, how), resolve_relay against every radio known now and the station's
    measured neighbours (topology.relay_resolver, with every station's radios: the decision is kept, not scoped)."""
    by_byte = {}
    for (n,) in dst.execute("SELECT node FROM known"):
        if radioid.is_meshtastic(n):
            by_byte.setdefault(radioid.relay_byte(n), []).append(n)
    for n in aliases:   # pre-2.8 numbers: relay bytes logged before an upgrade end in them
        if radioid.is_meshtastic(n):
            by_byte.setdefault(radioid.relay_byte(n), []).append(n)
    nbrs, cache = {}, {}

    def resolve(relay, station):
        k = (relay, station)
        if k not in cache:
            if station not in nbrs:
                nbrs[station] = {r[0] for r in dst.execute("SELECT node FROM nbr WHERE station = ?", (station,))}
            cands = [n for n in by_byte.get(relay, []) if n != station]
            cache[k] = resolve_relay(cands, nbrs[station], aliases)
        return cache[k]
    return resolve


READ = {"node_info": "ts, node", "links": "ts, a, b, snr, source, station",
        "packets": "ts, from_id, station, hops, relay, pkt_id, snr, rssi, json_extract(raw, '$.rxTime') AS rxt",
        "rx_hops": "ts, from_id, station, hops, relay, pkt_id, snr",
        "telemetry_full": "ts, node, kind, station, data"}
FILTER = {"telemetry_full": "(kind = 'localStats' OR kind LIKE 'meshcore_%')"}   # a radio's own reports

INSERT = ("INSERT OR IGNORE INTO ev (origin, src, station, ts, from_id, hops, relay, pkt_id, snr, relayer, how, a, b, "
          "source, mined, ldup, lkey) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")


def _add_rx(dst, rows, m, resolve, initial):
    out = []
    for r in rows:
        frm, st = m(r["from_id"]), m(r["station"])
        relayer = how = None
        if r["hops"] and r["relay"] is not None:
            relayer, how = resolve(r["relay"], st)
        out.append(("rx", r["rowid"], st, r["ts"], frm, r["hops"], r["relay"], r["pkt_id"], r["snr"], relayer, how,
                    None, None, None, 0, 0, None))
    dst.executemany(INSERT, out)
    if initial or not rows:
        return
    # a station's receptions can arrive after its packets/links (a sync catching up): they count those now
    for _o, _src, st, ts, frm, hops, relay, pkt_id, *_ in out:
        if pkt_id is not None:
            dst.execute("UPDATE ev SET mined = 1 WHERE origin = 'pkt' AND from_id = ? AND station IS ? AND pkt_id = ?",
                        (frm, st, pkt_id))
        if ts is None:
            continue
        if relay is not None:
            dst.execute("UPDATE ev SET mined = 1 WHERE origin = 'pkt' AND from_id = ? AND station IS ? AND hops IS ? "
                        "AND ts BETWEEN ? AND ? AND relay = ?", (frm, st, hops, ts - 5, ts + 5, relay))
        if hops == 0:   # a direct link is matched by the radio that heard it (its b), as topology did
            dst.execute("UPDATE ev SET mined = 1 WHERE origin = 'link' AND from_id = ? AND b IS ? AND hops = 0 "
                        "AND ts BETWEEN ? AND ?", (frm, st, ts - 5, ts + 5))


def _mined(dst, frm, hops, ts, st, relay=None, pkt_id=None):
    """topology's old mined(): the same transmission was logged as a reception at that station."""
    if pkt_id is not None and dst.execute("SELECT 1 FROM ev WHERE origin = 'rx' AND from_id = ? AND station IS ? AND "
                                          "pkt_id = ? LIMIT 1", (frm, st, pkt_id)).fetchone():
        return 1
    if ts is None:
        return 0
    q = ("SELECT 1 FROM ev WHERE origin = 'rx' AND from_id = ? AND station IS ? AND hops IS ? AND ts BETWEEN ? AND ?"
         + (" AND relay = ?" if relay is not None else "") + " LIMIT 1")
    args = (frm, st, hops, ts - 5, ts + 5) + ((relay,) if relay is not None else ())
    return 1 if dst.execute(q, args).fetchone() else 0


def _add_pkt(dst, rows, m, resolve, late=None):
    """Relayed packets from the packets table (the first copy the firmware handed over), as topology reads them; a
    late one at the time it was heard, a stored copy not at all."""
    out, late = [], late or {}
    for r in rows:
        frm, st = m(r["from_id"]), m(r["station"])
        if not r["hops"] or r["hops"] < 1 or r["relay"] is None or frm == st:
            continue
        ts, stored = late.get(r["rowid"], (r["ts"], 0))
        if stored:
            continue
        relayer, how = resolve(r["relay"], st)
        out.append(("pkt", r["rowid"], st, ts, frm, r["hops"], r["relay"], r["pkt_id"], r["snr"], relayer, how,
                    None, None, None, _mined(dst, frm, r["hops"], ts, st, r["relay"], r["pkt_id"]), 0, None))
    dst.executemany(INSERT, out)


def _add_links(dst, rows, m):
    for r in rows:
        a, b, st = m(r["a"]), m(r["b"]), m(r["station"])
        mined = _mined(dst, a, 0, r["ts"], b) if r["source"] == "direct" else 0
        lkey = json.dumps([a, b, r["source"], r["snr"], int(r["ts"] // LINK_BUCKET_S) if r["ts"] is not None else None])
        ldup = 1 if dst.execute("SELECT 1 FROM ev WHERE origin = 'link' AND lkey = ? LIMIT 1", (lkey,)).fetchone() else 0
        # from_id/hops mirror a direct link's sender and 0 hops, so a later reception can find it (_add_rx)
        dst.execute(INSERT, ("link", r["rowid"], st, r["ts"], a if r["source"] == "direct" else None,
                             0 if r["source"] == "direct" else None, None, None, r["snr"], None, None, a, b,
                             r["source"], mined, ldup, lkey))


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _add_tele(dst, rows, m):
    """A station radio's own reports: the local hours each was logging in (analytics._coverage) and the noise-floor,
    failed-reception and uptime readings (noise._readings), parsed once. `dkey` = what the combined view de-duplicates
    on (radio, kind, data, 2-minute bucket: analytics._first); it keeps the earliest of each."""
    hours, out = {}, []
    for r in rows:
        node, st, ts = m(r["node"]), m(r["station"]), r["ts"]
        if ts is None:
            continue
        k = (st, node, time.strftime("%Y-%m-%d %H", time.localtime(ts)))
        hours[k] = max(hours.get(k, ts), ts)
        if r["kind"] not in NOISE_KINDS:
            continue
        try:
            d = json.loads(r["data"] or "{}")
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        nf = bad = rx = up = None
        if r["kind"] == "localStats":
            nf, bad, rx, up = d.get("noiseFloor"), d.get("numPacketsRxBad"), d.get("numPacketsRx"), d.get("uptimeSeconds")
        elif r["kind"] == "meshcore_stats_radio":
            nf = d.get("noise_floor")
        elif r["kind"] == "meshcore_stats_packets":
            bad, rx = d.get("recv_errors"), d.get("recv")
        else:
            up = d.get("uptime_secs")
        dkey = hashlib.sha1(json.dumps([node, r["kind"], r["data"], int(ts // LINK_BUCKET_S)]).encode()).hexdigest()
        out.append([r["rowid"], st, node, ts, r["kind"], _num(nf), bad, rx, up, dkey])
    dst.executemany("INSERT INTO tele_hours VALUES (?, ?, ?, ?) ON CONFLICT(station, node, hour) DO UPDATE SET "
                    "max_ts = MAX(max_ts, excluded.max_ts)", [(*k, v) for k, v in hours.items()])
    dst.executemany("INSERT OR IGNORE INTO nrd (src, station, node, ts, kind, nf, bad, rx, up, dkey) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", out)
