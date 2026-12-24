"""Aggregations over mesh.db for the Analytics page.

Everything is computed in SQL over a read-only connection (WAL lets it read while the server
writes). Time is bucketed in *local* time, since "when is the mesh busy" is a local-clock question.

Coverage matters: the log only exists while the dashboard runs. A bucket counts as "covered" if our
radio's localStats report (~every 15 min) or any packet landed in it; uncovered buckets are returned as
gaps (null), never zeros, and rates are computed over covered hours only.
"""
import json
import math
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import corruption
import radioid

RANGES = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400, "all": None}
CONVERSATION_GAP_S = 45 * 60

# Port groups for the stacked traffic chart. Order is fixed (it's the colour order), never by rank.
PORT_GROUPS = [
    ("Text", {"TEXT_MESSAGE_APP", "TEXT_MESSAGE_COMPRESSED_APP"}),
    ("Position", {"POSITION_APP", "WAYPOINT_APP"}),
    ("Telemetry", {"TELEMETRY_APP"}),
    ("Node info", {"NODEINFO_APP"}),
    ("Routing", {"ROUTING_APP", "TRACEROUTE_APP", "NEIGHBORINFO_APP"}),
    ("Encrypted", {"ENCRYPTED"}),
]
OTHER = "Other"


def measured_neighbors(db, local):
    """Nodes with a MEASURED radio link to our radio (direct 0-hop reception, traceroute hop, neighbor report)."""
    if not local:
        return set()
    return {r[0] for r in db.execute(
        "SELECT a FROM links WHERE b = ? AND source IN ('direct','traceroute','neighborinfo') "
        "UNION SELECT b FROM links WHERE a = ? AND source IN ('direct','traceroute','neighborinfo')", (local, local))}


def resolve_relay(candidates, neighbors, aliases=None):
    """Which node a 1-byte relay ID refers to, or None.

    The relay that handed a copy to our radio must be within our radio's range. So when several known nodes
    share the byte, the one with a measured link to our radio is it - if exactly one has such a link.
    Returns (node or None, how): how is 'unique', 'by-link', 'ambiguous' or 'unknown'.
    A pre-2.8 number in `candidates` (relay bytes logged before a radio's upgrade end in its OLD number) counts
    as the radio's new number (aliases: old -> new).
    """
    if aliases:
        candidates = sorted({aliases.get(c, c) for c in candidates})
    if len(candidates) == 1:
        return candidates[0], "unique"
    if not candidates:
        return None, "unknown"
    linked = [c for c in candidates if c in neighbors]
    if len(linked) == 1:
        return linked[0], "by-link"
    return None, "ambiguous"


# A MeshCore station's packets (portnum MC_<payload type>) in the same groups, so a type keeps its colour on either mesh
MC_GROUPS = {"MC_GRP_TXT": "Text", "MC_TXT_MSG": "Text", "MC_ADVERT": "Node info", "MC_ACK": "Routing",
             "MC_PATH": "Routing", "MC_TRACE": "Routing"}


def port_group(port):
    if port in MC_GROUPS:
        return MC_GROUPS[port]
    for name, ports in PORT_GROUPS:
        if port in ports:
            return name
    return OTHER


# Tables whose rows were logged by a listening station (server.py tags them; see STATION_TABLES there).
STATION_TABLES = ("packets", "rx_hops", "tx_log", "messages", "traceroutes", "events", "links", "telemetry",
                  "telemetry_full", "positions", "node_info", "nodedb_snapshots", "mc_rx")
ALL_STATIONS = "*"   # ?station=* : every station combined
HOME = {"id": None}  # this server's own radio; server.py sets it on connect
# Listening stations' configured antenna locations, {node id: (lat, lon, alt or None)}: from this server's
# [station] location and from collectors' station reports (sync). server.py keeps it current.
STATION_LOCATIONS = {}


def station_location(nid):
    return STATION_LOCATIONS.get(nid)


def dist_m(lat1, lon1, lat2, lon2):
    """Great-circle distance in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(a))


# A station's own GPS fixes are positions rows with node = station = that radio and source = 'own' (Mesh._track_self:
# the radio's GPS) or 'phone' (the Android app: the phone's GPS, which is always within Bluetooth range of the
# radio). A mobile station has no fixed location; these say where it was. Every query reads them through OWN_FIX,
# written exactly like the positions_own_fix index's WHERE so SQLite can use that index.
OWN_FIX = "source IN ('own', 'phone')"
TRACK_MAX_AGE_S = 10 * 60  # an older fix doesn't say where a moving station is now


STAY_M = 100         # stay points: fixes all within this of the run's centre (a GPS in a cab jumps 100 m+)
STAY_S = 3 * 60      # ...for at least this long were one parked spot, whatever the GPS jitter says


def smooth_track(fixes, stay_m=STAY_M, stay_s=STAY_S):
    """Snap parked stretches of a track to one spot (stay-point detection), for analysis only: the stored fixes
    stay exactly as received. A GPS parked in a vehicle wanders tens of metres (multipath from the cab and
    nearby buildings, which the radio's PDOP / satellite count don't reveal), and every wander past the logger's
    25 m threshold looked like travel. A run of fixes each within stay_m of the run's running centre (not its
    first fix, which may sit at the edge of the jitter), lasting stay_s or more, becomes that centre.
    fixes: [(ts, lat, lon, ...)], sorted; returns the same shape."""
    out, n, i = [list(f) for f in fixes], len(fixes), 0
    while i < n:
        j, lat, lon = i + 1, fixes[i][1], fixes[i][2]
        while j < n and dist_m(lat, lon, fixes[j][1], fixes[j][2]) <= stay_m:
            j += 1
            lat += (fixes[j - 1][1] - lat) / (j - i)  # running mean of the run so far
            lon += (fixes[j - 1][2] - lon) / (j - i)
        if j - i > 1 and fixes[j - 1][0] - fixes[i][0] >= stay_s:
            for k in range(i, j):
                out[k][1], out[k][2] = lat, lon
            i = j
        else:
            i += 1
    return [tuple(f) for f in out]


def station_track(db, station, since, until):
    """A station's own GPS fixes in [since, until], oldest first: [(ts, lat, lon, alt), ...]."""
    return [tuple(r) for r in db.execute(
        "SELECT ts, lat, lon, alt FROM positions WHERE node = ?1 AND station = ?1 AND " + OWN_FIX + " "
        "AND (precision_bits IS NULL OR precision_bits >= 32) AND ts BETWEEN ?2 AND ?3 ORDER BY ts", (station, since, until))]


def station_position(db, station, ts, max_age_s=TRACK_MAX_AGE_S):
    """Where a listening station's antenna was at `ts`: (lat, lon, alt, "fixed" | "track"), or None.
    A configured location wins (a fixed station); otherwise its latest own GPS fix at or before ts, if
    recent enough. Not interpolated: between fixes it's the last place the station was known to be."""
    loc = STATION_LOCATIONS.get(station)
    if loc:
        return (*loc[:3], "fixed")
    r = db.execute("SELECT lat, lon, alt FROM positions WHERE node = ?1 AND station = ?1 AND " + OWN_FIX + " "
                   "AND (precision_bits IS NULL OR precision_bits >= 32) AND ts <= ?2 AND ts >= ?3 ORDER BY ts DESC LIMIT 1", (station, ts, ts - max_age_s)).fetchone()
    return (r[0], r[1], r[2], "track") if r else None

# "One station hearing another station's own radio": internal traffic between our stations, left out of
# the combined view (each station's own view still shows it: from there the other station is just a node).
# (A MeshCore packet often names no sender: from_id NULL is never another station, and must not turn the test NULL.)
_OTHER_STATION = "(from_id IS NOT NULL AND from_id IN (SELECT id FROM _stations) AND from_id != station)"


# Packets imported from a phone's data log (import_datalog.py): no packet id, so they can't be matched with
# the other stations' copies. Each station's own view shows them; the combined view leaves them out.
_IMPORTED = "(pkt_id IS NULL AND raw LIKE '{\"import\"%')"


def _first(table, partition, where="1"):
    """Combined-view TEMP view keeping the first row (by ts) of each `partition` group. {SRC}/{SEL} are the
    source table and its columns: main.<table> with its rowid, or the renumber-mapped view (_connect)."""
    return (f"CREATE TEMP VIEW {table} AS SELECT * FROM (SELECT {{SEL}}, ROW_NUMBER() OVER "
            f"(PARTITION BY {partition} ORDER BY ts) AS _copy FROM {{SRC}} AS t WHERE {where}) WHERE _copy = 1")


# The combined view: the same packet heard by several stations counts once (its first copy, by
# (sender, packet id)); every reception stays (each is a real reception, at its station); rows derived
# from packets (positions, telemetry, identities, neighbor links) are de-duplicated on their content
# within two minutes, since they carry no packet id. Approximation: a pair straddling a 2-minute bucket
# boundary counts twice.
_COMBINED = [  # packets: _combined_packets (built once per connection, not a view)
    f"CREATE TEMP VIEW rx_hops AS SELECT {{SEL}} FROM {{SRC}} WHERE NOT {_OTHER_STATION}",
    _first("messages", "CASE WHEN outgoing = 1 OR pkt_id IS NULL THEN rowid ELSE COALESCE(from_id, '') || ':' || pkt_id END"),
    _first("links", "a, b, source, snr, CAST(ts / 120 AS INT)", "{NS:a}"),
    _first("telemetry", "node, battery, voltage, ch_util, air_util, uptime, temperature, CAST(ts / 120 AS INT)", "{NS:node}"),
    # a station's own GPS fixes (OWN_FIX) are each kept: they're its track, not a reception to de-duplicate
    _first("positions", "source, CASE WHEN " + OWN_FIX + " THEN rowid END, node, lat, lon, alt, CAST(ts / 120 AS INT)",
           "{NS:node}"),
    _first("telemetry_full", "node, kind, data, CAST(ts / 120 AS INT)", "{NS:node}"),
    _first("node_info", "node, long_name, short_name, hw_model, role, public_key", "{NS:node}"),
]

# Rows a radio's STORED copy of an old packet produced (derived.py `late`, stored = 1): firmware 2.8 hands a newly
# connected phone the last packet it kept per radio, with its old rxTime and a fresh packet id, every connect. The
# loggers write the packet and what it carries (telemetry, a position, an identity) with the same ts, so those rows
# are found by (station, sender, ts). Left out of every analysis; the log keeps them.
FROM_STORED = {"telemetry": "node", "telemetry_full": "node", "positions": "node", "node_info": "node", "links": "a"}


def _not_stored(col, station=None):
    """SQL: the row (alias t) didn't come from a stored copy (needs derived.db attached as d)."""
    st = f" AND l.station = '{station}'" if station else ""
    return (f"NOT EXISTS (SELECT 1 FROM d.late l WHERE l.stored = 1{st} AND l.station = t.station AND l.ts = t.ts "
            f"AND l.from_id = t.{col})")


def _late_packets(db, frm, sel, station=None):
    """The scoped `packets` view with derived.db's late rows applied: stored copies left out, and a packet the radio
    handed over late (held while no client was connected) at the time it was HEARD (`heard`), so hourly counts and
    the drive map put it where it happened. Two arms so the ts index still serves the usual rows. Also `lpackets`:
    the same rows at the time they were LOGGED, one arm (a join on it keeps its indexes; the messages log is in
    logged time too)."""
    cols = [r[1] for r in db.execute("PRAGMA main.table_info(packets)")]
    where = f"station = '{station}' AND " if station else ""
    lst = f" AND l.station = '{station}'" if station else ""
    arm2 = ", ".join("l.heard AS ts" if c == "ts" else f"p.{c} AS {c}" for c in cols)
    db.execute(f"CREATE TEMP VIEW lpackets AS SELECT {sel} FROM {frm} WHERE {where}rowid NOT IN "
               f"(SELECT rid FROM d.late l WHERE l.stored = 1{lst})")
    db.execute(f"CREATE TEMP VIEW packets AS SELECT {sel} FROM {frm} WHERE {where}rowid NOT IN "
               f"(SELECT rid FROM d.late l WHERE 1{lst}) "
               f"UNION ALL SELECT p.rowid AS rowid, {arm2} FROM d.late l JOIN {frm} p ON p.rowid = l.rid "
               f"WHERE l.stored = 0{lst}")


# Firmware 2.8 renumbers radios (nodeids.py). Where the log holds a radio under its old number too, every
# node-number column is read through _alias (old -> new) so the radio's history is one radio: its packets,
# telemetry, links, identity and, for a listening station, the station column itself. The stored rows are
# untouched. Costs a lookup per row and column, and filters on the mapped columns can't use the indexes, so
# it only happens when there is an alias.
ID_COLUMNS = ("from_id", "to_id", "node", "station", "a", "b", "target")


def _alias_views(db, path):
    """Create the renumber-mapped TEMP views _a_<table>; returns the alias map ({} = none, no views)."""
    import nodeids
    aliases = nodeids.info(path)["aliases"]
    if not aliases:
        return {}
    db.execute("CREATE TEMP TABLE _alias (old TEXT PRIMARY KEY, new TEXT NOT NULL) WITHOUT ROWID")
    db.executemany("INSERT INTO _alias VALUES (?, ?)", aliases.items())
    for t in STATION_TABLES:
        cols = [r[1] for r in db.execute(f"PRAGMA main.table_info({t})")]
        sel = ", ".join(f"COALESCE((SELECT new FROM _alias WHERE old = {c}), {c}) AS {c}" if c in ID_COLUMNS else c
                        for c in cols)
        db.execute(f"CREATE TEMP VIEW _a_{t} AS SELECT rowid AS rowid, {sel} FROM main.{t}")
    return aliases


def alias_map(db):
    """old -> new node numbers this connection maps (empty when nothing was renumbered)."""
    if not db.execute("SELECT 1 FROM sqlite_temp_master WHERE name = '_alias'").fetchone():
        return {}
    return dict(db.execute("SELECT old, new FROM _alias").fetchall())


def scope_local(station):
    """The radio that "our radio" means for a scope: the station itself, or this server's radio when combined."""
    return HOME["id"] if station == ALL_STATIONS else station


def is_combined(db):
    return bool(db.execute("SELECT 1 FROM sqlite_temp_master WHERE name = '_stations'").fetchone())


def station_ids(db, local):
    """The listening stations in this view (combined: every one; otherwise just the one)."""
    if is_combined(db):
        return [r[0] for r in db.execute("SELECT id FROM _stations ORDER BY id")]
    return [local] if local else []


def _combined_packets(db, m):
    """The combined view's `packets`: the first copy of each (sender, packet id), worked out once per connection (one
    analysis reads it a dozen-plus times; as a view it re-ran the window every time), indexed like the table. The
    window reads only the columns it needs and the rows are then copied straight from main.packets: building it as
    `SELECT * FROM <window view>` dragged every raw JSON through the window and the renumber mapping, 1.6 s per
    request at 246k packets (2026-12-12), and the Analytics page makes ten at once ("All stations" took a minute to
    load). `m(col)` maps a node-number column through the 2.8 aliases (identity when there are none)."""
    cols = [r[1] for r in db.execute("PRAGMA main.table_info(packets)")]
    db.execute("DROP VIEW IF EXISTS temp.packets")
    other = f"({m('from_id')} IS NOT NULL AND {m('from_id')} IN (SELECT id FROM _stations) AND {m('from_id')} != {m('station')})"
    keep = (f"SELECT rid FROM (SELECT rowid AS rid, ROW_NUMBER() OVER (PARTITION BY CASE WHEN pkt_id IS NULL THEN rowid "
            f"ELSE COALESCE({m('from_id')}, '') || ':' || pkt_id END ORDER BY ts) AS _copy FROM main.packets "
            f"WHERE NOT {other} AND NOT {_IMPORTED}) WHERE _copy = 1")
    sel = ", ".join(f"{m(c)} AS {c}" if c in ID_COLUMNS else c for c in cols)
    db.execute(f"CREATE TEMP TABLE _combined_packets AS SELECT rowid AS rowid, {sel} FROM main.packets WHERE rowid IN ({keep})")
    db.execute("CREATE INDEX temp._combined_packets_ts ON _combined_packets(ts)")
    db.execute("CREATE INDEX temp._combined_packets_from ON _combined_packets(from_id, ts)")
    db.execute("CREATE TEMP VIEW packets AS SELECT * FROM _combined_packets")


def _connect(path, station=None):
    """Read-only connection. With a station, every station-tagged table is shadowed by a TEMP view of that
    station's rows only: unqualified table names resolve to temp first, so every query in the analytics
    modules is scoped to one listening station without being rewritten. rowid passes through (the anatomy
    links use it) and the (station, ts) indexes keep the views fast."""
    if station and station != ALL_STATIONS and not radioid.is_radio_id(station):
        raise ValueError(f"not a station id: {station!r}")
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        db.row_factory = sqlite3.Row
        import derived   # (derived imports this module)
        has_d = derived.attach(db, path)   # derived.db: the shared intermediate data, scoped below like the tables
        aliases = _alias_views(db, path)
        src = (lambda t: (f"_a_{t}", "*")) if aliases else (lambda t: (f"main.{t}", "rowid AS rowid, *"))
        if station == ALL_STATIONS:
            m = (lambda c: f"COALESCE((SELECT new FROM _alias WHERE old = {c}), {c})") if aliases else (lambda c: c)
            db.execute(f"CREATE TEMP TABLE _stations AS SELECT DISTINCT {m('station')} AS id FROM "
                       "(SELECT DISTINCT station FROM main.packets WHERE station IS NOT NULL)")
            for sql in _COMBINED:
                t = sql.split()[3]  # CREATE TEMP VIEW <table> ...
                if t in FROM_STORED:
                    sql = sql.replace("{NS:" + FROM_STORED[t] + "}", _not_stored(FROM_STORED[t]) if has_d else "1")
                db.execute(sql.replace("{SRC}", src(t)[0]).replace("{SEL}", src(t)[1]))
            if has_d:   # the first copies, kept up to date in derived.db (aliases already applied)
                cols = ", ".join(r[1] for r in db.execute("PRAGMA main.table_info(packets)"))
                db.execute(f"CREATE TEMP VIEW packets AS SELECT rid AS rowid, {cols} FROM d.cpackets")
                db.execute("CREATE TEMP VIEW ev AS SELECT * FROM d.ev WHERE (origin != 'pkt' OR src IN (SELECT rid FROM d.cpackets)) "
                           "AND (origin != 'link' OR ldup = 0) AND (origin = 'link' OR NOT (from_id IS NOT NULL AND from_id IN "
                           "(SELECT id FROM _stations) AND from_id != station))")
                db.execute("CREATE TEMP VIEW th AS SELECT * FROM d.tele_hours")
                db.execute("CREATE TEMP VIEW nrd AS SELECT * FROM d.nrd n WHERE NOT EXISTS (SELECT 1 FROM d.nrd o WHERE "
                           "o.dkey = n.dkey AND (o.ts < n.ts OR (o.ts = n.ts AND o.src < n.src)))")   # _first's copy
            else:
                _combined_packets(db, m)
        elif station:
            station = aliases.get(station, station)  # asked for by its pre-2.8 number
            for t in STATION_TABLES:
                frm, sel = src(t)
                if has_d and t == "packets":
                    _late_packets(db, frm, sel, station)
                    continue
                ns = f" AND {_not_stored(FROM_STORED[t], station)}" if has_d and t in FROM_STORED else ""
                db.execute(f"CREATE TEMP VIEW {t} AS SELECT {sel} FROM {frm} AS t WHERE station = '{station}'{ns}")
            if has_d:
                for v, t in (("ev", "ev"), ("th", "tele_hours"), ("nrd", "nrd")):
                    db.execute(f"CREATE TEMP VIEW {v} AS SELECT * FROM d.{t} WHERE station = '{station}'")
        else:
            for t in STATION_TABLES:
                frm, sel = src(t)
                if has_d and t == "packets":
                    _late_packets(db, frm, sel)
                elif has_d and t in FROM_STORED:
                    db.execute(f"CREATE TEMP VIEW {t} AS SELECT {sel} FROM {frm} AS t WHERE {_not_stored(FROM_STORED[t])}")
                elif aliases:
                    db.execute(f"CREATE TEMP VIEW {t} AS SELECT * FROM _a_{t}")
            if has_d:
                for v, t in (("ev", "ev"), ("th", "tele_hours"), ("nrd", "nrd")):
                    db.execute(f"CREATE TEMP VIEW {v} AS SELECT * FROM d.{t}")
        if not db.execute("SELECT 1 FROM sqlite_temp_master WHERE name = 'lpackets'").fetchone():
            db.execute("CREATE TEMP VIEW lpackets AS SELECT * FROM packets")   # (no late rows applied here)
    except BaseException:   # setup failed part way: don't leak the connection
        db.close()
        raise
    return db


def stations(path):
    """Every station that has logged anything: id, first/last packet, counts. For the station picker."""
    db = _connect(path)
    try:
        return [dict(r) for r in db.execute(
            "SELECT station AS id, MIN(ts) AS first, MAX(ts) AS last, COUNT(*) AS packets FROM packets "
            "WHERE station IS NOT NULL GROUP BY station ORDER BY first")]
    finally:
        db.close()


def _bucket_starts(since, until, bucket):
    """Every bucket start (local time) from since to until, so empty/uncovered ones still exist."""
    start = datetime.fromtimestamp(since).replace(minute=0, second=0, microsecond=0)
    step = timedelta(hours=1)
    if bucket == "day":
        start = start.replace(hour=0)
        step = timedelta(days=1)
    out, t = [], start
    end = datetime.fromtimestamp(until)
    while t <= end:
        out.append(t)
        t += step
    return out


def compute(db_path, range_key, local_id, describe):
    """describe(node_id) -> {"name", "short", "hw", "role", "isBase"}"""
    if range_key not in RANGES:
        raise ValueError(f"range must be one of {', '.join(RANGES)}")
    db = _connect(db_path, local_id)
    try:
        out = _compute(db, range_key, scope_local(local_id) or "", describe)
        out["firmware28"] = _firmware28(db, db_path, out["since"], describe)
        return out
    finally:
        db.close()


def _firmware28(db, db_path, since, describe):
    """How many of the radios heard each day number themselves the firmware 2.8 way (nodeids.py). Only
    radios whose key we've heard can be told apart, so the share is of those."""
    import nodeids
    info = nodeids.info(db_path)
    days = defaultdict(set)
    for day, nid in db.execute("SELECT strftime('%Y-%m-%d', ts, 'unixepoch', 'localtime'), from_id FROM packets "
                               "WHERE ts >= ? GROUP BY 1, 2", (since,)):
        days[day].add(nid)
    heard = set().union(*days.values()) if days else set()
    return {"days": [{"day": d, "heard": len(ns), "keyed": len(ns & info["keyed"]), "v28": len(ns & info["v28"])}
                     for d, ns in sorted(days.items())],
            "heard": len(heard), "keyed": len(heard & info["keyed"]),
            "radios": [{"id": n, "name": describe(n)["name"]} for n in sorted(heard & info["v28"])],
            "renumbered": [{"old": o, "new": n, "name": describe(n)["name"]} for o, n in sorted(info["aliases"].items())]}


RHYTHM_S = 7 * 86400  # the weekly rhythm card's window


def _window(db, range_key):
    """(since, until, first_ever, bucket, strftime format) for a range key."""
    if range_key not in RANGES:
        raise ValueError(f"range must be one of {', '.join(RANGES)}")
    until = time.time()
    first_ever = db.execute("SELECT MIN(ts) FROM packets").fetchone()[0] or until
    since = max(first_ever, until - RANGES[range_key]) if RANGES[range_key] else first_ever
    bucket = "hour" if until - since <= 8 * 86400 else "day"
    return since, until, first_ever, bucket, ("%Y-%m-%d %H:00" if bucket == "hour" else "%Y-%m-%d")


def _coverage(db, since, local):
    """Local-time hours ('YYYY-MM-DD HH') in which the dashboard was demonstrably logging (combined view:
    in which any station was). The radio's own reports' hours come from derived.db's tele_hours when attached."""
    has_th = bool(db.execute("SELECT 1 FROM sqlite_temp_master WHERE name = 'th'").fetchone())
    if is_combined(db):
        hours = {r[0] for r in db.execute(
            "SELECT DISTINCT hour FROM th WHERE node IN (SELECT id FROM _stations) AND max_ts >= ?" if has_th else
            "SELECT strftime('%Y-%m-%d %H', ts, 'unixepoch', 'localtime') FROM telemetry_full "
            "WHERE (kind='localStats' OR kind LIKE 'meshcore_%') AND node IN (SELECT id FROM _stations) AND ts >= ? GROUP BY 1",
            (since,))}
        hours |= {r[0] for r in db.execute(
            "SELECT strftime('%Y-%m-%d %H', ts, 'unixepoch', 'localtime') FROM packets "
            "WHERE ts >= ? AND (from_id IS NULL OR from_id NOT IN (SELECT id FROM _stations)) GROUP BY 1", (since,))}
        return hours
    hours = {r[0] for r in db.execute(
        "SELECT DISTINCT hour FROM th WHERE node = ? AND max_ts >= ?" if has_th else
        "SELECT strftime('%Y-%m-%d %H', ts, 'unixepoch', 'localtime') FROM telemetry_full "
        "WHERE (kind='localStats' OR kind LIKE 'meshcore_%') AND node=? AND ts >= ? GROUP BY 1", (local, since))}
    hours |= {r[0] for r in db.execute(
        "SELECT strftime('%Y-%m-%d %H', ts, 'unixepoch', 'localtime') FROM packets "
        "WHERE ts >= ? AND from_id IS NOT ? GROUP BY 1", (since, local))}
    return hours


def _covered(start, bucket, covered_hours):
    if bucket == "hour":
        return start.strftime("%Y-%m-%d %H") in covered_hours
    day = start.strftime("%Y-%m-%d")
    return any(h.startswith(day) for h in covered_hours)


def _compute(db, range_key, local, describe):
    since, until, first_ever, bucket, fmt = _window(db, range_key)
    q = lambda sql, *a: db.execute(sql, a).fetchall()  # noqa: E731
    # packets "heard": everything except our own radio's output (MeshCore packets that name no sender included)
    P = "FROM packets WHERE ts >= ? AND from_id IS NOT ?"

    # ---- coverage (hourly, always — the heatmap and presence need hour resolution)
    covered_hours = _coverage(db, since, local)
    covered_hours_n = len(covered_hours)

    # ---- traffic over time, by port group
    counts = defaultdict(Counter)
    for r in q(f"SELECT strftime('{fmt}', ts, 'unixepoch', 'localtime') AS b, portnum, COUNT(*) AS n {P} GROUP BY 1, 2",
               since, local):
        counts[r["b"]][port_group(r["portnum"])] += r["n"]
    # Channel utilization / TX airtime: our radio's once-a-minute deviceMetrics. localStats carries them only
    # every ~15 min and only for the previous minute (47 values on 2026-10-06, swinging 1-15 %, mean 2.6 %
    # against 0.68 % per-minute), so it's used only for nodes online, which deviceMetrics doesn't have.
    util = {r["b"]: r for r in q(
        f"SELECT strftime('{fmt}', ts, 'unixepoch', 'localtime') AS b, "
        "AVG(json_extract(data, '$.channelUtilization')) AS ch, AVG(json_extract(data, '$.airUtilTx')) AS air "
        "FROM telemetry_full WHERE kind='deviceMetrics' AND node=? AND ts >= ? GROUP BY 1", local, since)}
    online = {r["b"]: r["online"] for r in q(
        f"SELECT strftime('{fmt}', ts, 'unixepoch', 'localtime') AS b, AVG(json_extract(data, '$.numOnlineNodes')) AS online "
        "FROM telemetry_full WHERE kind='localStats' AND node=? AND ts >= ? GROUP BY 1", local, since)}
    groups = [g for g, _ in PORT_GROUPS] + [OTHER]
    series = []
    for start in _bucket_starts(since, until, bucket):
        key = start.strftime(fmt)
        covered = _covered(start, bucket, covered_hours)
        c = counts.get(key, Counter())
        u = util.get(key)
        series.append({
            "t": start.timestamp(), "label": key, "covered": covered,
            "total": sum(c.values()) if covered else None,
            "byGroup": {g: c.get(g, 0) for g in groups} if covered else None,
            "chUtil": u["ch"] if u else None, "airUtil": u["air"] if u else None,
            "online": online.get(key),
        })

    # ---- weekly rhythm: packets per *covered* hour, by local weekday x hour. Always the rolling past 7 days,
    # whatever the range (a 24 h range filled one or two days). It starts on the hour after now - 7 days, so
    # every weekday-hour slot is one hour of the week and the current hour isn't counted twice.
    rhythm_since = max(first_ever, (int(until - RHYTHM_S) // 3600 + 1) * 3600)
    slot_hours = Counter()
    for h in _coverage(db, rhythm_since, local):
        d = datetime.strptime(h, "%Y-%m-%d %H")
        slot_hours[(int(d.strftime("%w")), d.hour)] += 1
    heat = []
    for r in q(f"SELECT CAST(strftime('%w', ts, 'unixepoch', 'localtime') AS INT) AS dow, "
               f"CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INT) AS hr, COUNT(*) AS n {P} GROUP BY 1, 2",
               rhythm_since, local):
        hours = slot_hours.get((r["dow"], r["hr"]), 0)
        heat.append({"dow": r["dow"], "hour": r["hr"], "packets": r["n"], "hours": hours,
                     "perHour": r["n"] / hours if hours else None})
    heat_cov = [{"dow": k[0], "hour": k[1], "hours": v} for k, v in sorted(slot_hours.items())]

    # ---- nodes
    first_seen_ever = {r[0]: r[1] for r in q("SELECT from_id, MIN(ts) FROM packets WHERE from_id IS NOT NULL GROUP BY from_id")}
    groups_by_node = defaultdict(Counter)
    for r in q(f"SELECT from_id, portnum, COUNT(*) {P} AND from_id IS NOT NULL GROUP BY 1, 2", since, local):
        groups_by_node[r[0]][port_group(r[1])] += r[2]
    nodes = []
    for r in q(f"""SELECT from_id, COUNT(*) AS n, MIN(ts) AS first, MAX(ts) AS last,
                 COUNT(DISTINCT strftime('%Y-%m-%d %H', ts, 'unixepoch', 'localtime')) AS hours,
                 AVG(CASE WHEN hops = 0 THEN snr END) AS snr0, AVG(CASE WHEN hops = 0 THEN rssi END) AS rssi0,
                 SUM(hops = 0) AS direct, MIN(hops) AS min_hops, AVG(hops) AS avg_hops, MAX(hops) AS max_hops,
                 SUM(via_mqtt) AS mqtt, GROUP_CONCAT(DISTINCT portnum) AS ports
                 {P} AND from_id IS NOT NULL GROUP BY from_id""", since, local):
        d = describe(r["from_id"])
        nodes.append({
            "id": r["from_id"], **d, "packets": r["n"], "byGroup": dict(groups_by_node[r["from_id"]]),
            "first": r["first"], "last": r["last"], "firstEver": first_seen_ever.get(r["from_id"]),
            "hoursSeen": r["hours"], "presence": r["hours"] / covered_hours_n if covered_hours_n else None,
            "perDay": r["n"] / (covered_hours_n / 24) if covered_hours_n else None,
            "snrDirect": r["snr0"], "rssiDirect": r["rssi0"], "direct": r["direct"] or 0,
            "minHops": r["min_hops"], "avgHops": r["avg_hops"], "maxHops": r["max_hops"], "mqtt": r["mqtt"] or 0,
        })
    nodes.sort(key=lambda n: -n["packets"])

    # ---- distributions
    ports = [{"port": r[0], "group": port_group(r[0]), "count": r[1]}
             for r in q(f"SELECT portnum, COUNT(*) {P} GROUP BY 1 ORDER BY 2 DESC", since, local)]
    hops = [{"hops": r[0], "count": r[1]}
            for r in q(f"SELECT hops, COUNT(*) {P} GROUP BY 1 ORDER BY 1", since, local)]

    # relays: packets carry only the low byte of the relayer's node number; resolve when unambiguous
    # A relayer may never have sent a packet of its own that we logged; traceroutes and links still name it.
    known_ids = set(first_seen_ever) | {r[0] for r in q("SELECT DISTINCT node FROM node_info")}
    known_ids |= {r[0] for r in q("SELECT a FROM links UNION SELECT b FROM links")}
    aliases = alias_map(db)
    known_ids |= set(aliases)  # old numbers: relay bytes logged before a radio's 2.8 upgrade end in them
    neighbors = measured_neighbors(db, local)
    relays = []
    for r in q(f"SELECT relay, COUNT(*) {P} AND hops > 0 AND relay IS NOT NULL GROUP BY 1 ORDER BY 2 DESC",
               since, local):
        hexb = f"{r[0]:02x}"
        # Meshtastic radios only: a MeshCore id (or a MeshCore packet's empty sender) is never a relay byte's owner
        cands = sorted(i for i in known_ids if radioid.relay_byte(i) == r[0] and i != local)
        chosen, how = resolve_relay(cands, neighbors, aliases)
        # list the resolved node first (alone) so the UI shows it; keep the full set for the tooltip
        relays.append({"byte": hexb, "count": r[1], "resolvedBy": how, "allCandidates": len(cands),
                       "candidates": [{"id": c, **describe(c)} for c in ([chosen] if chosen else cands)]})

    # ---- conversations
    msgs = q("""SELECT m.ts, m.from_id, m.to_id, m.text, m.outgoing, m.encrypted, m.pkt_id, m.status, m.station,
                       json_extract(p.raw, '$.decoded.replyId') AS reply_id,
                       json_extract(p.raw, '$.decoded.emoji') AS emoji,
                       p.hops AS hops, p.snr AS snr
                FROM messages m
                LEFT JOIN lpackets p ON +p.pkt_id = m.pkt_id AND p.from_id = m.from_id
                     AND p.ts BETWEEN m.ts - 600 AND m.ts + 600   -- logged together; lets the ts index do it (was 3.6 s)
                WHERE m.ts >= ? ORDER BY m.ts""", since)
    by_pkt = {}
    threads = []
    open_thread = {}
    talkers = Counter()
    for m in msgs:
        broadcast = m["to_id"] in ("^all", "!ffffffff") or not m["to_id"]
        # MeshCore and Meshtastic channel messages are different meshes: never one thread. A MeshCore channel message
        # names its sender only in its text ("Name: text"), and a direct one may not name it at all.
        mc = radioid.is_meshcore(m["station"])
        key = ("mc:^all" if mc else "^all") if broadcast else "|".join(sorted((m["from_id"] or "", m["to_id"] or "")))
        th = open_thread.get(key)
        if th is None or m["ts"] - th["end"] > CONVERSATION_GAP_S:
            th = {"key": key, "kind": "channel" if broadcast else "direct", "start": m["ts"], "end": m["ts"],
                  "messages": [], "people": Counter(), "protocol": "meshcore" if mc else "meshtastic"}
            threads.append(th)
            open_thread[key] = th
        sender = m["from_id"]
        item = {"ts": m["ts"], "from": sender, "name": describe(sender)["name"], "text": m["text"],
                "outgoing": bool(m["outgoing"]), "encrypted": bool(m["encrypted"]), "status": m["status"],
                "hops": m["hops"], "snr": m["snr"], "emoji": bool(m["emoji"])}
        if m["reply_id"] and m["reply_id"] in by_pkt:
            ref = by_pkt[m["reply_id"]]
            item["replyTo"] = {"name": ref["name"], "text": ref["text"][:80]}
        if m["pkt_id"]:
            by_pkt[m["pkt_id"]] = item
        th["messages"].append(item)
        th["end"] = m["ts"]
        if sender:
            th["people"][sender] += 1
            if not m["encrypted"]:
                talkers[sender] += 1
    conversations = []
    for th in reversed(threads):  # newest first
        conversations.append({
            "kind": th["kind"], "protocol": th["protocol"], "start": th["start"], "end": th["end"],
            "count": len(th["messages"]),
            "people": [{"id": i, "name": describe(i)["name"], "count": c} for i, c in th["people"].most_common()],
            "messages": th["messages"][-300:],
        })

    # ---- headline numbers
    # every packet heard, MeshCore ones that name no sender included (the node list leaves those out)
    total = q(f"SELECT COUNT(*) {P}", since, local)[0][0]
    ch = [s["chUtil"] for s in series if s["chUtil"] is not None]
    # a phantom (a damaged copy of another radio's packet, corruption.py) stays in the list, flagged, but isn't counted
    real = [n for n in nodes if not corruption.phantom(n.get("corrupt"))]
    new_nodes = [n for n in real if n["firstEver"] and n["firstEver"] >= since]
    kpis = {
        "packets": total, "nodes": len(real), "newNodes": len(new_nodes), "damagedSenders": len(nodes) - len(real),
        "messages": sum(1 for m in msgs if not m["encrypted"]),
        "conversations": len(conversations),
        "chUtilAvg": sum(ch) / len(ch) if ch else None,
        "perHour": total / covered_hours_n if covered_hours_n else None,
        "coveredHours": covered_hours_n, "spanHours": (until - since) / 3600,
    }
    return {
        "range": range_key, "since": since, "until": until, "bucket": bucket, "firstEver": first_ever,
        "groups": groups, "kpis": kpis, "series": series, "heat": heat, "heatCoverage": heat_cov,
        "nodes": nodes, "ports": ports, "hops": hops, "relays": relays,
        "talkers": [{"id": i, "name": describe(i)["name"], "count": c} for i, c in talkers.most_common(15)],
        "newNodes": [{"id": n["id"], "name": n["name"], "firstEver": n["firstEver"]} for n in
                     sorted(new_nodes, key=lambda n: -n["firstEver"])],
        "conversations": conversations[:100],
        "privacy": _privacy(db, since, until, bucket, fmt, local, covered_hours),
    }


# Fallback when the radio's channel list hasn't been read yet: default LongFast (hash 0x08).
FALLBACK_CHANNELS = [{"index": 0, "role": "PRIMARY", "name": "LongFast", "hash": 0x08, "encrypted": True, "publicKey": True}]


def _readable_channels(db):
    """Channels our radio can decrypt, as recorded by the server from the radio's config on connect."""
    try:
        r = db.execute("SELECT value FROM settings WHERE key = 'radio_channels'").fetchone()
    except sqlite3.OperationalError:
        r = None
    if r:
        v = json.loads(r[0])
        return v["channels"], "radio", v.get("ts")
    return FALLBACK_CHANNELS, "fallback", None


def _privacy_category(channel, directed, readable):
    if channel in readable:
        return f"rd-{channel:02x}" + ("-d" if directed else "")
    if channel == 0 and directed:
        return "dm"  # end-to-end (PKI) encrypted direct messages carry channel 0
    return f"ch-{channel:02x}" if channel is not None else "unknown"


def _privacy(db, since, until, bucket, fmt, local, covered_hours):
    """Readable vs private traffic, in aggregate, from every over-the-air reception (rx_hops).

    Counts distinct packets (sender + packet id), not copies, so a busy relay doesn't inflate a channel.
    """
    q = lambda sql, *a: db.execute(sql, a).fetchall()  # noqa: E731
    chans, chan_source, chan_ts = _readable_channels(db)
    readable = {c["hash"]: c for c in chans}
    mining_since = q("SELECT MIN(ts) FROM rx_hops")[0][0]
    counts = defaultdict(Counter)
    for r in q(f"""SELECT strftime('{fmt}', ts, 'unixepoch', 'localtime') AS b, channel, directed,
                          COUNT(DISTINCT from_id || ':' || pkt_id) AS n
                   FROM rx_hops WHERE ts >= ? AND from_id != ? GROUP BY 1, 2, 3""", since, local):
        counts[r["b"]][_privacy_category(r["channel"], r["directed"], readable)] += r["n"]
    cats = Counter()
    for c in counts.values():
        cats.update(c)
    readable_keys = [k for c in chans for k in (f"rd-{c['hash']:02x}", f"rd-{c['hash']:02x}-d") if k in cats]
    private_channels = sorted(k for k in cats if k.startswith("ch-") or k == "unknown")
    groups = readable_keys + (["dm"] if "dm" in cats else []) + private_channels
    series = []
    for start in _bucket_starts(since, until, bucket):
        key = start.strftime(fmt)
        step = timedelta(hours=1) if bucket == "hour" else timedelta(days=1)
        # a bucket has data only if the dashboard was logging AND reception mining had started
        covered = _covered(start, bucket, covered_hours) and mining_since is not None \
            and (start + step).timestamp() > mining_since
        c = counts.get(key, Counter())
        series.append({"t": start.timestamp(), "covered": covered,
                       "total": sum(c.values()) if covered else None,
                       "byGroup": {g: c.get(g, 0) for g in groups} if covered else None})
    channels = []
    for r in q("""SELECT channel, COUNT(DISTINCT from_id || ':' || pkt_id) AS packets, COUNT(*) AS copies,
                         SUM(directed = 0) AS bcast, SUM(directed = 1) AS direct,
                         COUNT(DISTINCT from_id) AS senders, MIN(ts) AS first, MAX(ts) AS last
                  FROM rx_hops WHERE ts >= ? AND from_id != ? GROUP BY channel ORDER BY packets DESC""", since, local):
        info = readable.get(r["channel"])
        channels.append({**dict(r), "readable": info is not None, "name": info["name"] if info else None,
                         "publicKey": info["publicKey"] if info else None})
    total = sum(cats.values())
    unreadable = sum(v for k, v in cats.items() if not k.startswith("rd-"))
    return {"groups": groups, "series": series, "channels": channels, "miningSince": mining_since,
            "readable": chans, "readableSource": chan_source, "readableTs": chan_ts,
            "totals": dict(cats), "total": total, "unreadable": unreadable,
            "privateChannels": len([k for k in private_channels if k != "unknown"])}
