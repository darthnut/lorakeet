"""RF topology of the mesh: which radios have been observed hearing each other.

An edge means two radios exchanged packets over the air directly (one heard the other with no relay
in between). It says nothing about who was talking to whom; a relay carries everyone's traffic.

Evidence, strongest first:
  direct       our radio heard the node with 0 hops (we measured the SNR)
  traceroute   consecutive hops in a traced path (each hop measured the SNR)
  neighborinfo the node's own NeighborInfo report of who it hears
  relay        the last hop of a relayed packet must have been heard by us directly; and when a packet
               took exactly one hop, its sender must have been heard by that relayer. Packets name the
               relayer by one byte only, so this is used only when exactly one known node matches.
"""
import bisect
import json
import threading
from collections import defaultdict

import corruption
import derived
import radioid
from analytics import (OWN_FIX, _connect, alias_map, is_combined, smooth_track, _coverage, _window, measured_neighbors, port_group, resolve_relay, scope_local,
                       station_ids, station_location)

MEASURED = ("direct", "traceroute", "neighborinfo")


def relay_resolver(db, local):
    """relay byte -> (node id or None, how), as resolve_relay decides it against every known node."""
    known = {r[0] for r in db.execute("SELECT from_id FROM packets UNION SELECT node FROM node_info "
                                      "UNION SELECT a FROM links UNION SELECT b FROM links") if r[0]}
    aliases = alias_map(db)
    known |= set(aliases)  # pre-2.8 numbers: relay bytes logged before an upgrade end in them
    by_byte = defaultdict(list)
    for nid in known:
        if radioid.is_meshtastic(nid) and nid != local:
            by_byte[radioid.relay_byte(nid)].append(nid)
    neighbors = measured_neighbors(db, local)
    return lambda relay: resolve_relay(by_byte.get(relay, []), neighbors, aliases)


def mc_prefix_resolver(db):
    """MeshCore paths name each repeater by a short prefix of its public key (1-3 bytes, as hex). A prefix -> the one
    known MeshCore radio it can be, or None (no radio known with it, or more than one: never guessed). Repeaters and
    room servers are the radios that pass packets on, so they're preferred when a chat radio shares the prefix."""
    nodes = db.execute("SELECT node, role FROM node_info WHERE node LIKE 'mc:%' AND rowid IN "
                       "(SELECT MAX(rowid) FROM node_info WHERE node LIKE 'mc:%' GROUP BY node)").fetchall()
    cache = {}

    def resolve(prefix):
        if prefix not in cache:
            hits = [(n, role) for n, role in nodes if n.startswith("mc:" + prefix)]
            relays = [n for n, role in hits if role in ("repeater", "room")]
            pick = relays if relays else [n for n, _ in hits]
            cache[prefix] = pick[0] if len(pick) == 1 else None
        return cache[prefix]
    return resolve


def mc_chain(r, resolve):
    """One MeshCore reception as the radios it passed: [sender or None, repeater or None per hop, ..., station]. A
    trace's path holds SNRs, not prefixes: no chain."""
    if r["payload_name"] == "TRACE":
        return None
    hops = [x for x in (r["path"] or "").split(",") if x]
    return [r["from_id"]] + [resolve(h) for h in hops] + [r["at"]], hops


_inflight = {}             # (db, range, station) -> [threading.Event, result]
_inflight_lock = threading.Lock()


def compute(db_path, range_key, local_id, describe):
    """The graph for a range. Calls arriving while the same one is being worked out wait for it and share it (the
    Network tab's map and critical relays ask for the same graph at once). Nothing is kept afterwards. Callers only
    read the result."""
    key = (str(db_path), range_key, local_id)
    with _inflight_lock:
        job = _inflight.get(key)
        mine = job is None
        if mine:
            job = _inflight[key] = [threading.Event(), None]
    if not mine:
        job[0].wait(600)
        if job[1] is not None:
            return job[1]
    try:
        db = _connect(db_path, local_id)
        try:
            out = _compute(db, range_key, scope_local(local_id) or "", describe)
        finally:
            db.close()
        if mine:
            job[1] = out
        return out
    finally:
        if mine:
            with _inflight_lock:
                _inflight.pop(key, None)
            job[0].set()


def _compute(db, range_key, local, describe, since=None, collect=None):
    """since: start earlier than the range (graphmetrics.history needs a window before its first day). collect: a
    list that gets every edge observation as (a, b, source, ts), for a graph at any moment, not just the range's."""
    rng_since, until, *_ = _window(db, range_key)
    since = rng_since if since is None else min(since, rng_since)
    q = lambda sql, *a: db.execute(sql, a).fetchall()  # noqa: E731
    tracks = station_tracks(db, since, until)
    locate = _track_locator(tracks)

    edges = {}

    def add(a, b, source, snr=None, ts=None):
        if not a or not b or a == b or a in ("^all", "!ffffffff") or b in ("^all", "!ffffffff"):
            return
        key = tuple(sorted((a, b)))
        e = edges.setdefault(key, {"a": key[0], "b": key[1], "sources": defaultdict(int), "snr": [], "last": 0, "where": {}})
        e["sources"][source] += 1
        if snr is not None:
            e["snr"].append(snr)
        e["last"] = max(e["last"], ts or 0)
        if collect is not None and ts is not None:
            collect.append((key[0], key[1], source, ts))
        for end in (a, b):  # a moving station: remember where it was when this link was seen
            if end in tracks:
                e["where"].setdefault(end, []).append(locate(end, ts))

    # relay inference, only when the 1-byte relay ID maps to exactly one known node. Resolved against the
    # neighbours of the station that heard it (a relay must be in THAT station's range).
    resolvers = {}
    ambiguous = unknown = by_link = 0

    def relay_evidence(frm, relay, hops, snr, ts, at=None, resolved=None):
        nonlocal ambiguous, unknown, by_link
        at = at or local
        if resolved is None:
            if at not in resolvers:
                resolvers[at] = relay_resolver(db, at)
            resolved = resolvers[at](relay)
        relayer, how = resolved
        if relayer is None:
            if how == "unknown":
                unknown += 1
            else:
                ambiguous += 1
            return
        by_link += how == "by-link"
        if at and relayer != at:
            add(relayer, at, "relay", snr, ts)  # this copy reached the station from the relayer; SNR is that hop's
        if hops == 1 and relayer != frm:
            add(frm, relayer, "relay", None, ts)  # one hop: the sender was heard by the relayer

    rx_rows = 0
    if derived.attached(db):
        # derived.db (derived.py): every observation once, its relay byte resolved when it was logged, packet/link
        # observations a reception already counts marked `mined`. Same order as below: links, packets, receptions.
        # combined: a station hearing another station's own radio is left out of the receptions, so a direct link
        # that such a reception "mined" still counts (as it did when matched against the combined receptions)
        other = (" OR (origin = 'link' AND a IN (SELECT id FROM _stations) AND a != b)") if is_combined(db) else ""
        for r in q("SELECT origin, station, ts, from_id, hops, relay, snr, relayer, how, a, b, source FROM ev WHERE ts >= ? "
                   f"AND (mined = 0{other}) ORDER BY CASE origin WHEN 'link' THEN 0 WHEN 'pkt' THEN 1 ELSE 2 END, ts", since):
            o, at = r["origin"], r["station"] or local
            if o == "link":
                add(r["a"], r["b"], r["source"], r["snr"], r["ts"])
                continue
            if o == "rx":
                rx_rows += 1
                if r["hops"] == 0:
                    if r["from_id"] != at:
                        add(r["from_id"], at, "direct", r["snr"], r["ts"])
                    continue
                if r["hops"] is None or r["relay"] is None:
                    continue
            relay_evidence(r["from_id"], r["relay"], r["hops"], r["snr"], r["ts"], at, resolved=(r["relayer"], r["how"]))
        rx_start = q("SELECT MIN(ts) FROM ev WHERE origin = 'rx' AND ts >= ?", since - 60)[0][0]
    else:
        # Receptions mined from the firmware debug log (rx_hops) see every copy, duplicates included; the
        # packets table sees the first copy the firmware passed to us. Use both, but skip a packet-based
        # observation when a reception with the same sender, relay byte and hop count was logged within a
        # few seconds: that's the same transmission. (Neither table stores a packet id, so match on these.)
        rx = q("SELECT from_id, relay, hops, snr, ts, pkt_id, COALESCE(station, ?) AS at FROM rx_hops WHERE ts >= ?",
               local, since - 60)
        rx_index = defaultdict(list)
        rx_ids = set()
        for r in rx:
            rx_index[(r["from_id"], r["hops"], r["at"])].append((r["ts"], r["relay"]))
            if r["pkt_id"] is not None:
                rx_ids.add((r["from_id"], r["pkt_id"], r["at"]))

        def mined(frm, hops, ts, relay=None, pkt_id=None, at=None):
            at = at or local
            if pkt_id is not None and (frm, pkt_id, at) in rx_ids:
                return True  # exact: the same packet was mined from that station's reception log
            return any(abs(t - ts) <= 5 and (relay is None or rl == relay) for t, rl in rx_index.get((frm, hops, at), ()))

        # measured links recorded as they happened (direct receptions, traceroute hops, neighbor reports)
        for r in q("SELECT a, b, source, snr, ts FROM links WHERE ts >= ?", since):
            if r["source"] == "direct" and mined(r["a"], 0, r["ts"], at=r["b"]):
                continue  # the same 0-hop reception is counted from rx_hops below
            add(r["a"], r["b"], r["source"], r["snr"], r["ts"])

        for r in q("SELECT from_id, relay, hops, snr, ts, pkt_id, COALESCE(station, ?) AS at FROM packets WHERE ts >= ? "
                   "AND hops >= 1 AND relay IS NOT NULL AND from_id != COALESCE(station, ?)", local, since, local):
            if not mined(r["from_id"], r["hops"], r["ts"], r["relay"], r["pkt_id"], r["at"]):
                relay_evidence(r["from_id"], r["relay"], r["hops"], r["snr"], r["ts"], r["at"])

        for r in rx:
            if r["ts"] < since:
                continue
            rx_rows += 1
            if r["hops"] == 0:
                if r["from_id"] != r["at"]:
                    add(r["from_id"], r["at"], "direct", r["snr"], r["ts"])  # the station heard the originator itself
            elif r["hops"] is not None and r["relay"] is not None:
                relay_evidence(r["from_id"], r["relay"], r["hops"], r["snr"], r["ts"], r["at"])
        rx_start = min((r["ts"] for r in rx), default=None)

    # MeshCore receptions: each names the repeaters it came through (key prefixes, resolved only when unambiguous).
    # A heard-direct advert is a measured link; a path's links are inferred (a short prefix stands for the radio).
    mc_resolve = mc_prefix_resolver(db)
    mc_rows = 0
    for r in q("SELECT ts, from_id, path, hops, snr, payload_name, COALESCE(station, ?) AS at FROM mc_rx WHERE ts >= ?",
               local, since):
        chain = mc_chain(r, mc_resolve)
        if not chain:
            continue
        mc_rows += 1
        nodes_on, _ = chain
        if r["hops"] == 0:
            add(r["from_id"], r["at"], "direct", r["snr"], r["ts"])   # nothing between (add skips an unnamed sender)
            continue
        for i, (a, b) in enumerate(zip(nodes_on, nodes_on[1:])):
            add(a, b, "path", r["snr"] if i == len(nodes_on) - 2 else None, r["ts"])   # the SNR is the last hop's

    # a phantom (a damaged copy of another radio's packet, corruption.py) isn't a radio: no node, no links
    ph = {i for e in edges.values() for i in (e["a"], e["b"]) if corruption.phantom(describe(i).get("corrupt"))}
    if ph:
        edges = {k: e for k, e in edges.items() if e["a"] not in ph and e["b"] not in ph}

    # nodes: every endpoint, with identity, latest position and activity in range
    ids = {i for e in edges.values() for i in (e["a"], e["b"])}
    pos = _positions(db, ids, tracks)
    pkts = {r[0]: r[1] for r in q("SELECT from_id, COUNT(*) FROM packets WHERE ts >= ? GROUP BY 1", since)}
    degree = defaultdict(int)
    for e in edges.values():
        degree[e["a"]] += 1
        degree[e["b"]] += 1
    nodes = [{"id": i, **describe(i), "packets": pkts.get(i, 0), "degree": degree[i],
              "lat": pos.get(i, (None, None))[0], "lon": pos.get(i, (None, None))[1]} for i in sorted(ids)]

    out_edges = []
    for e in edges.values():
        src = dict(e["sources"])
        out_edges.append({
            "a": e["a"], "b": e["b"], "sources": src, "count": sum(src.values()),
            "measured": any(s in src for s in MEASURED),
            "snr": sum(e["snr"]) / len(e["snr"]) if e["snr"] else None, "last": e["last"],
            **({"anchors": {s: _anchors(pts) for s, pts in e["where"].items()}} if e["where"] else {}),
        })
    out_edges.sort(key=lambda e: -e["count"])
    return {"range": range_key, "since": since, "until": until, "local": local, "stations": station_ids(db, local),
            "nodes": nodes, "edges": out_edges, "tracks": {k: v["track"] for k, v in tracks.items() if k in ids},
            "stats": {"nodes": len(nodes), "edges": len(out_edges),
                      "measured": sum(e["measured"] for e in out_edges),
                      "inferred": sum(not e["measured"] for e in out_edges),
                      "ambiguousRelayPackets": ambiguous, "unknownRelayPackets": unknown,
                      "relayResolvedByLink": by_link, "receptionsMined": rx_rows, "meshcoreReceptions": mc_rows,
                      "miningSince": rx_start}}


# ---------------------------------------------------------------- moving stations

TRACK_POINTS_MAX = 4000      # per station per response: longer tracks are thinned evenly
TRACK_FIX_MAX_AGE_S = 12 * 60  # same rule as drive.py: an older fix doesn't say where the station is


def station_tracks(db, since, until):
    """Listening stations with their own exact GPS fixes in range (a moving station, e.g. a car):
    {station: {"track": [[ts, lat, lon], ...], "dwell": (lat, lon)}}. The track starts with the last fix
    before the range, so the station has a place from the start. "dwell" is where it spent the most time
    (fixes weighted by how long until the next one, capped at TRACK_FIX_MAX_AGE_S, in ~200 m squares):
    the one spot to draw it at when a single place is needed."""
    exact = OWN_FIX + " AND node = station AND (precision_bits IS NULL OR precision_bits >= 32)"
    out = {}
    for (sid,) in db.execute(f"SELECT DISTINCT node FROM positions WHERE {exact} AND ts BETWEEN ? AND ?", (since, until)).fetchall():
        before = db.execute(f"SELECT ts, lat, lon FROM positions WHERE {exact} AND node = ? AND ts < ? ORDER BY ts DESC LIMIT 1",
                            (sid, since)).fetchall()
        pts = [list(r) for r in smooth_track([tuple(r) for r in before] + [tuple(r) for r in db.execute(
            f"SELECT ts, lat, lon FROM positions WHERE {exact} AND node = ? AND ts BETWEEN ? AND ? ORDER BY ts", (sid, since, until))])]
        weight = defaultdict(float)
        cells = defaultdict(list)
        for i, (ts, lat, lon) in enumerate(pts):
            nxt = pts[i + 1][0] if i + 1 < len(pts) else until
            w = max(0.0, min(nxt, until) - max(ts, since))
            w = min(w, TRACK_FIX_MAX_AGE_S)
            key = (round(lat / 0.002), round(lon / 0.003))  # ~200 m at these latitudes
            weight[key] += w
            cells[key].append((lat, lon, w))
        best = max(weight, key=weight.get)
        c = cells[best]
        tot = sum(w for *_, w in c)
        dwell = ((sum(la * w for la, _, w in c) / tot, sum(lo * w for _, lo, w in c) / tot) if tot
                 else (sum(la for la, _, _ in c) / len(c), sum(lo for _, lo, _ in c) / len(c)))
        if len(pts) > TRACK_POINTS_MAX:
            step = len(pts) / TRACK_POINTS_MAX
            pts = [pts[int(i * step)] for i in range(TRACK_POINTS_MAX)] + [pts[-1]]
        out[sid] = {"track": [[round(t, 1), round(la, 6), round(lo, 6)] for t, la, lo in pts], "dwell": dwell}
    return out


ANCHOR_GRID = (0.02, 0.03)  # degrees: ~2 km squares, where a moving station's link observations are grouped
ANCHORS_MAX = 8


def _track_locator(tracks):
    """(station, ts) -> where a moving station was then: its latest fix at or before ts, if no older than
    TRACK_FIX_MAX_AGE_S (as drive.py), else None."""
    times = {s: [p[0] for p in v["track"]] for s, v in tracks.items()}

    def locate(station, ts):
        tr, ts_list = tracks[station]["track"], times[station]
        if ts is None:
            return None
        i = bisect.bisect_right(ts_list, ts) - 1
        return (tr[i][1], tr[i][2]) if i >= 0 and ts - tr[i][0] <= TRACK_FIX_MAX_AGE_S else None
    return locate


def _anchors(points):
    """Where a moving station saw one link: its positions at each observation grouped into ~2 km squares,
    [[lat, lon, observations], ...], busiest first. The map draws the link from these spots: drawn from the
    station's marker (where it spent the range), a link seen on the road would cross half the state.
    Observations with no recent fix aren't placed anywhere."""
    groups = defaultdict(list)
    for p in points:
        if p:
            groups[(round(p[0] / ANCHOR_GRID[0]), round(p[1] / ANCHOR_GRID[1]))].append(p)
    out = [[round(sum(la for la, _ in g) / len(g), 5), round(sum(lo for _, lo in g) / len(g), 5), len(g)] for g in groups.values()]
    return sorted(out, key=lambda a: -a[2])[:ANCHORS_MAX]


def _positions(db, ids, tracks):
    """Where to draw each radio: a moving station at its dwell spot; another station at its newest EXACT
    position (never a channel-rounded copy of its broadcast) or its configured location; any other radio at
    its newest reported position."""
    pos = {r[0]: (r[1], r[2]) for r in db.execute("SELECT node, lat, lon, MAX(ts) FROM positions GROUP BY node")}
    stations = {r[0] for r in db.execute("SELECT DISTINCT station FROM positions WHERE station IS NOT NULL")}
    for i in ids:
        if i in tracks:
            pos[i] = tracks[i]["dwell"]
        elif i in stations:
            r = db.execute("SELECT lat, lon FROM positions WHERE node = ? AND (precision_bits IS NULL OR precision_bits >= 32) "
                           "ORDER BY ts DESC LIMIT 1", (i,)).fetchone()
            if r:
                pos[i] = (r[0], r[1])
            elif station_location(i):
                pos[i] = station_location(i)[:2]
            else:
                pos.pop(i, None)  # only a rounded position: a box kilometres wide, not where the station is
        elif i not in pos and station_location(i):
            pos[i] = station_location(i)[:2]
    return pos


# ---------------------------------------------------------------- traffic replay

REPLAY_CAP = 50000  # events per response; the newest are kept when a range holds more


def replay(db_path, range_key, local_id, describe):
    db = _connect(db_path, local_id)
    try:
        out = _replay(db, range_key, scope_local(local_id) or "")
        ids = ({e["from"] for e in out["events"]} | {e["relay"] for e in out["events"] if e.get("relay")}
               | {i for e in out["events"] for i in e.get("path", []) + e.get("back", []) if i})
        ids |= {e["at"] for e in out["events"] if e.get("at")}
        tracks = station_tracks(db, out["since"], out["until"])
        pos = _positions(db, ids, tracks)
        out["tracks"] = {k: v["track"] for k, v in tracks.items()}
        out["nodes"] = {i: {**describe(i), "lat": pos.get(i, (None, None))[0], "lon": pos.get(i, (None, None))[1]}
                        for i in sorted(i for i in ids if i)}
        return out
    finally:
        db.close()


def _replay(db, range_key, local):
    """Every over-the-air event in the range, in time order, for animating on the topology graph.

    One event per reception our radio logged, duplicates included (rx_hops), plus first copies from
    `packets` that the debug-log miner didn't see, plus our own transmissions (tx_log). Each names only
    what the radio actually knew: the originator, the hop count and the 1-byte relay ID (resolved to a node
    only when unambiguous). The path between originator and relayer is never invented: when hops > 1 the
    intermediate radios are unknown, and the event says so.
    """
    since, until, *_ = _window(db, range_key)
    q = lambda sql, *a: db.execute(sql, a).fetchall()  # noqa: E731
    resolvers = {}

    def resolve_at(at):
        if at not in resolvers:
            resolvers[at] = relay_resolver(db, at)
        return resolvers[at]
    port, rowid = {}, {}  # (sender, packet id) -> port number / packets rowid (for the packet anatomy link)
    for r in q("SELECT from_id, pkt_id, portnum, rowid FROM packets WHERE ts >= ? AND pkt_id IS NOT NULL", since - 600):
        port[(r[0], r[1])], rowid[(r[0], r[1])] = r[2], r[3]

    events = []
    seen = set()  # (from, pkt_id, hops, relay) of mined receptions, to skip the same copy from `packets`
    for r in q("SELECT ts, from_id, relay, hops, snr, pkt_id, to_id, COALESCE(station, ?) AS at FROM rx_hops "
               "WHERE ts >= ? ORDER BY ts", local, since):
        seen.add((r["from_id"], r["pkt_id"], r["hops"], r["relay"], r["at"]))
        p = port.get((r["from_id"], r["pkt_id"]))
        events.append(_event(r, p, resolve_at(r["at"]), local, "rx", rowid.get((r["from_id"], r["pkt_id"]))))
    # MeshCore: every reception (mc_rx), each with the chain of radios it came through; its first hearing in packets
    # (named MC_*, often without a sender) is that same reception, so it isn't a second event
    mc_resolve, mc_rowid = mc_prefix_resolver(db), {}
    for r in q("SELECT rowid, pkt_id FROM packets WHERE ts >= ? AND substr(portnum, 1, 3) = 'MC_'", since - 600):
        mc_rowid[r["pkt_id"]] = r["rowid"]
    for r in q("SELECT ts, from_id, path, hops, snr, payload_name, packet_hash, COALESCE(station, ?) AS at FROM mc_rx "
               "WHERE ts >= ? ORDER BY ts", local, since):
        port_mc = f"MC_{r['payload_name']}"
        e = {"ts": r["ts"], "kind": "mc", "from": r["from_id"], "group": port_group(port_mc), "portnum": port_mc,
             "hops": r["hops"]}
        chain = mc_chain(r, mc_resolve)
        if chain:
            e["path"], e["prefixes"] = chain[0][1:-1], chain[1]
        if r["at"] and r["at"] != local:
            e["at"] = r["at"]
        if r["snr"] is not None:
            e["snr"] = r["snr"]
        h = r["packet_hash"] or ""
        row = mc_rowid.get(int(h[:13], 16)) if h else None
        row = row or (mc_rowid.get(int(h[:15], 16)) if h else None)   # rows logged before the 52-bit ids
        if row:
            e["row"] = row
        events.append(e)
    for r in q("SELECT ts, from_id, relay, hops, snr, pkt_id, to_id, portnum, rowid, COALESCE(station, ?) AS at "
               "FROM packets WHERE ts >= ? AND from_id IS NOT COALESCE(station, ?) "
               "AND (portnum IS NULL OR substr(portnum, 1, 3) != 'MC_') ORDER BY ts", local, since, local):
        if (r["from_id"], r["pkt_id"], r["hops"], r["relay"], r["at"]) in seen:
            continue
        events.append(_event(r, r["portnum"], resolve_at(r["at"]), local, "rx", r["rowid"]))
    # tx_log has no port number; our own sent texts are known from `messages`, the rest stay unknown
    texts = {r[0] for r in q("SELECT pkt_id FROM messages WHERE outgoing = 1 AND pkt_id IS NOT NULL")}
    for r in q("SELECT ts, from_id, to_id, pkt_id, COALESCE(station, ?) AS at FROM tx_log WHERE ts >= ? ORDER BY ts",
               local, since):
        events.append({"ts": r["ts"], "from": r["at"] or r["from_id"], "kind": "tx", "to": r["to_id"],
                       "group": "Text" if r["pkt_id"] in texts else "Unknown"})
    # Our successful traceroutes: the only multi-hop paths known hop by hop (every hop measured its SNR),
    # including links between radios we never hear. Animated out along the route and back.
    for r in q("SELECT ts, target, forward, back, origin, done_ts, COALESCE(station, ?) AS at FROM traceroutes "
               "WHERE ts >= ? AND status = 'ok' AND forward IS NOT NULL", local, since):
        fwd, back = json.loads(r["forward"]), json.loads(r["back"] or "[]")
        events.append({"ts": r["ts"], "kind": "trace", "group": "Routing", "from": r["at"], "to": r["target"],
                       "path": [h.get("id") for h in fwd], "snr": [h.get("snr") for h in fwd],
                       "back": [h.get("id") for h in back], "snrBack": [h.get("snr") for h in back],
                       "origin": r["origin"], "doneTs": r["done_ts"]})
    events.sort(key=lambda e: e["ts"])
    # Text messages we could read, once each (several stations, or our own copy and a relayed one, can log the
    # same packet): the replay highlights them as they play. A channel number means different things on
    # different radios, so it's named from the logging station's own channel list (its latest connect snapshot).
    names = _channel_names(db)
    messages, seen_msg = [], set()
    for r in q("SELECT ts, from_id, to_id, channel, text, pkt_id, COALESCE(station, ?) AS at FROM messages WHERE ts >= ? "
               "AND COALESCE(encrypted, 0) = 0 AND text IS NOT NULL AND text != '' ORDER BY ts", local, since):
        k = (r["from_id"], r["pkt_id"]) if r["pkt_id"] is not None else ("row", r["ts"], r["text"])
        if k in seen_msg:
            continue
        seen_msg.add(k)
        direct = bool(r["to_id"]) and r["to_id"] not in ("^all", "!ffffffff")
        messages.append({"ts": r["ts"], "from": r["from_id"], "to": r["to_id"], "text": r["text"][:240],
                         "channel": r["channel"], "direct": direct,
                         "channelName": None if direct else names.get(r["at"], {}).get(r["channel"] or 0)})
    truncated = len(events) > REPLAY_CAP
    if truncated:
        events = events[-REPLAY_CAP:]
    return {"range": range_key, "since": since, "until": until, "local": local, "stations": station_ids(db, local),
            "events": events, "messages": messages,
            "coveredHours": sorted(_coverage(db, since, local)), "truncated": truncated,
            "miningSince": (q("SELECT MIN(ts) FROM rx_hops")[0][0])}


def _channel_names(db):
    """{station: {channel index: name}} from each station's latest connect snapshot (keys already removed)."""
    out = {}
    for st, detail in db.execute("SELECT station, detail FROM events WHERE kind = 'connected' AND station IS NOT NULL "
                                 "ORDER BY ts"):
        try:
            chans = json.loads(detail).get("channels") or []
        except (TypeError, ValueError):
            continue
        out[st] = {c.get("index", 0): ((c.get("settings") or {}).get("name") or "LongFast") for c in chans
                   if c.get("role") in ("PRIMARY", "SECONDARY")}
    return out


def _event(r, portnum, resolve, local, kind, row=None):
    relayer, how = (None, None)
    if r["hops"] and r["relay"] is not None:
        relayer, how = resolve(r["relay"])
    e = {"ts": r["ts"], "from": r["from_id"], "hops": r["hops"], "kind": kind,
         "group": port_group(portnum) if portnum else "Unknown", "to": r["to_id"]}
    if r["at"] and r["at"] != local:
        e["at"] = r["at"]  # heard by another station: the animation ends there, not at our radio
    if r["hops"]:
        e["relay"] = relayer
        e["relayByte"] = r["relay"]
        e["relayHow"] = how
    if r["snr"] is not None:
        e["snr"] = r["snr"]
    if portnum and portnum.startswith("MC_"):
        e["portnum"] = portnum   # a MeshCore packet (often no sender): the replay log mustn't read it as Meshtastic
    if row is not None:
        e["row"] = row
    return e
