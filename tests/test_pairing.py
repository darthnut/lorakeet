"""Pairing stations with a hub: codes, the hub's registry (tokens stored only as hashes, claimed by the first station
that uses them, revocable), the connection test, and the Stations page's endpoints, against a real hub handler."""
import hashlib
import gzip
import http.client
import json
import threading
import time

import pytest

import pairing
import server
import runtime
import store as store_mod
import web as web_mod
import sync as sync_mod


def test_codes_round_trip_and_damage_is_explained():
    code = pairing.make_code(["http://192.0.2.10:5190", "http://198.51.100.9:5190"], "t" * 32, "Home")
    c = pairing.parse_code(code[:30] + "\n" + code[30:])          # pasted with a line break
    assert c == {"hubs": ["http://192.0.2.10:5190", "http://198.51.100.9:5190"], "token": "t" * 32, "name": "Home", "kind": "station", "hubId": ""}
    for bad in ("", "hello", "lk1-", code[:-12]):
        with pytest.raises(ValueError):
            pairing.parse_code(bad)


def test_registry_keeps_only_hashes_and_binds_to_the_first_station(tmp_path):
    reg = pairing.Pairings(tmp_path / "stations.json")
    e, token = reg.create("Garage Pi")
    assert token not in (tmp_path / "stations.json").read_text()
    assert reg.check("wrong-token-xxxxxxxxxxxx", "!a0000001") is None
    assert reg.check(token, "!a0000001", bind=False) == "ok" and reg.list()[0]["station"] is None  # a hello doesn't claim
    assert reg.check(token, "!a0000001") == "ok" and reg.list()[0]["station"] == "!a0000001"
    assert reg.check(token, "!a0000002") == "other-station"           # a copied code is no use to another radio
    assert pairing.Pairings(tmp_path / "stations.json").check(token, "!a0000001") == "ok"  # survives a restart
    reg.revoke(e["id"])
    assert reg.check(token, "!a0000001") == "revoked"
    reg.forget(station="!a0000001")
    assert reg.list() == []


def test_allow_flags():
    assert pairing.allow_flags(pairing.allow_networks(True, False)) == {"lan": True, "tailscale": False}
    assert pairing.allow_flags(pairing.allow_networks(False, True)) == {"lan": False, "tailscale": True}


class _Mesh:
    connected, paused, port, local_id, iface, host = True, False, "COM9", "!a0000009", None, None
    pos = {}
    station_ids = set()

    def name(self, nid):
        return "Hub radio"

    def describe(self, nid):
        return {"name": nid}

    def own_fix_now(self):
        return None

    def ingested(self, *a):
        pass


@pytest.fixture
def hub(tmp_path, monkeypatch):
    cfgfile = tmp_path / "lorakeet.toml"
    cfgfile.write_text('[sync]\nmode = "hub"\n', encoding="utf-8")
    monkeypatch.setenv("LORAKEET_CONFIG", str(cfgfile))
    monkeypatch.setattr(runtime, "DATA_DIR", tmp_path)
    monkeypatch.setitem(server.CFG["sync"], "mode", "hub")
    monkeypatch.setitem(server.CFG["sync"], "token", "")
    monkeypatch.setitem(server.CFG["sync"], "station_tokens", [])
    monkeypatch.setitem(server.CFG["sync"], "allow", pairing.allow_networks(True, False))
    store = store_mod.Store(tmp_path / "mesh.db")
    store.station = _Mesh.local_id
    mesh = _Mesh()
    srv = web_mod.ThreadingHTTPServer(("127.0.0.1", 0), web_mod.make_handler(
        mesh, store, None, None, sync_mod.Hub(store, on_rows=mesh.ingested), None))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    host = f"127.0.0.1:{srv.server_address[1]}"
    monkeypatch.setattr(pairing, "hub_addresses", lambda port: [{"url": f"http://{host}", "kind": "lan", "ip": "127.0.0.1"}])

    def req(method, path, body=None, headers=None):
        c = http.client.HTTPConnection(host, timeout=10)
        c.request(method, path, body=body if isinstance(body, bytes) else json.dumps(body) if body is not None else None,
                  headers={"Content-Type": "application/json", **(headers or {})})
        r = c.getresponse()
        return r.status, json.loads(r.read())

    yield req, host, cfgfile
    srv.shutdown()
    store.close()


def _report(req, token, station):
    body = gzip.compress(json.dumps({"protocol": 1, "station": station, "meta": {"name": "Garage"}}).encode())
    return req("POST", "/api/ingest", body, {"Content-Encoding": "gzip", "Authorization": f"Bearer {token}",
                                             "X-Lorakeet-Station": station})


def test_pair_test_send_claim_and_revoke(hub):
    req, host, _ = hub
    st, d = req("POST", "/api/hub/pair", {"label": "Garage Pi"})
    assert st == 200 and d["code"].startswith("lk1-")
    c = pairing.parse_code(d["code"])
    assert d["qr"].startswith("<svg") and "</svg>" in d["qr"]  # the same code as a QR, for the Android app
    result, _ = pairing.test_hubs(c["hubs"], c["token"], "!a0000001")
    assert result["ok"] and result["hubName"] == "Hub radio"
    assert result["addresses"] == c["hubs"]   # hello lists the hub's addresses: a station keeps its list current
    assert _report(req, c["token"], "!a0000001") == (200, {"ok": True})        # claims the pairing
    assert _report(req, c["token"], "!a0000002")[0] == 403                      # another radio can't reuse it
    info = req("GET", "/api/hub")[1]
    row = next(s for s in info["stations"] if s["id"] == "!a0000001")
    assert row["pairing"]["label"] == "Garage Pi" and row["name"] == "Garage"
    req("POST", "/api/hub/station", {"action": "rename", "station": "!a0000001", "name": "Workshop"})
    assert next(s for s in req("GET", "/api/hub")[1]["stations"] if s["id"] == "!a0000001")["name"] == "Workshop"
    # renaming the pairing changes only its label: the same code keeps working
    req("POST", "/api/hub/station", {"action": "relabel", "pairing": row["pairing"]["id"], "label": " Workshop Pi "})
    assert next(s for s in req("GET", "/api/hub")[1]["stations"] if s["id"] == "!a0000001")["pairing"]["label"] == "Workshop Pi"
    assert _report(req, c["token"], "!a0000001") == (200, {"ok": True})
    st, d = req("POST", "/api/hub/station", {"action": "relabel", "pairing": row["pairing"]["id"], "label": "  "})
    assert st == 400 and "name" in d["error"]
    req("POST", "/api/hub/station", {"action": "revoke", "pairing": row["pairing"]["id"]})
    assert _report(req, c["token"], "!a0000001")[0] == 401
    bad = pairing.hello(f"http://{host}", c["token"], "!a0000001")
    assert not bad["ok"] and "revoked" in bad["hint"]


def test_unreachable_hub_is_explained():
    r = pairing.hello("http://127.0.0.1:9", "t" * 32, timeout=2)               # nothing listens on port 9
    assert not r["ok"] and "Can't reach the hub" in r["hint"]


def test_hub_mode_and_join_write_the_settings(hub, tmp_path):
    req, host, cfgfile = hub
    st, d = req("POST", "/api/hub/mode", {"mode": "hub", "lan": True, "tailscale": False})
    assert st == 200 and d["allow"] == {"lan": True, "tailscale": False}
    assert req("POST", "/api/hub/mode", {"mode": "hub", "lan": False, "tailscale": False})[0] == 400
    code = req("POST", "/api/hub/pair", {"label": "Me"})[1]["code"]
    st, d = req("POST", "/api/hub/join", {"code": code})                        # this test hub joins itself
    assert st == 200 and d["saved"] and 'mode = "collector"' in cfgfile.read_text(encoding="utf-8")
    assert req("POST", "/api/hub/join", {"code": pairing.make_code(["http://127.0.0.1:9"], "x" * 32)})[0] == 409


def test_a_peer_cant_take_another_peers_hub_id(tmp_path):
    reg = pairing.Pairings(tmp_path / "stations.json")
    a, _ = reg.create("Sam", kind="peer")
    b, _ = reg.create("Alex", kind="peer")
    assert reg.bind(a["id"], hub="hub-sam")
    assert not reg.bind(b["id"], hub="hub-sam")          # Alex claiming to be Sam's hub
    assert reg.bind(b["id"], hub="hub-alex")
    reg.revoke(a["id"])
    c, _ = reg.create("Sam again", kind="peer")
    assert reg.bind(c["id"], hub="hub-sam")              # revoked (a leaked code): Sam can pair again with a new one


def test_the_station_template_is_a_valid_config_before_pairing():
    """setup-station.sh copies it; a collector without a token is refused, so the service would never start and
    `server.py --join` (which loads the config first) couldn't run either."""
    import tomllib
    from pathlib import Path
    import config
    text = (Path(__file__).resolve().parent.parent / "deploy" / "station.example.toml").read_text(encoding="utf-8")
    config._validate(config._merge(config.DEFAULTS, tomllib.loads(text)))


def test_join_reads_the_code_from_stdin(tmp_path):
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    toml = tmp_path / "lorakeet.toml"
    toml.write_text(f'[storage]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n', encoding="utf-8")
    r = subprocess.run([sys.executable, str(root / "server.py"), "--join", "-"], input="lk1-not-a-real-code\n",
                       capture_output=True, text=True, cwd=root, env={**__import__("os").environ, "LORAKEET_CONFIG": str(toml)},
                       timeout=60)
    assert r.returncode != 0 and "Not joined" in (r.stdout + r.stderr)


def test_forget_takes_a_station_off_the_list_though_its_data_stays(hub):
    # a station whose radio went away (reflashed, retired): its rows keep it in the database, but Forget means "stop
    # listing it" (it once stayed listed, and kept raising "isn't syncing" alerts after every restart)
    req, _, _ = hub
    c = pairing.parse_code(req("POST", "/api/hub/pair", {"label": "Old radio"})[1]["code"])
    rows = [{"src_rowid": 1, "station": "!a0000001", "ts": time.time() - 60, "from_id": "!a0000005", "portnum": "TEXT_MESSAGE_APP"}]
    body = gzip.compress(json.dumps({"protocol": 1, "station": "!a0000001", "table": "packets", "rows": rows}).encode())
    assert req("POST", "/api/ingest", body, {"Content-Encoding": "gzip", "Authorization": f"Bearer {c['token']}",
                                             "X-Lorakeet-Station": "!a0000001"})[0] == 200
    listed = lambda: {s["id"] for s in req("GET", "/api/hub")[1]["stations"]}  # noqa: E731
    assert "!a0000001" in listed()
    req("POST", "/api/hub/station", {"action": "forget", "station": "!a0000001"})
    assert "!a0000001" not in listed()          # off the list, though its packets are still logged


def test_a_phone_pairing_claims_several_radios_and_a_station_pairing_one(tmp_path):
    reg = pairing.Pairings(tmp_path / "stations.json")
    _, phone = reg.create("Pixel", max_stations=4)
    for k in range(1, 5):
        assert reg.check(phone, f"!a000000{k}") == "ok"
    assert reg.check(phone, "!a0000005") == "other-station"            # four radios at most
    assert pairing.stations_of(reg.list()[0]) == [f"!a000000{k}" for k in range(1, 5)]
    reg.forget(station="!a0000002")                                    # forgetting one radio keeps the phone's pairing
    assert pairing.stations_of(reg.list()[0]) == ["!a0000001", "!a0000003", "!a0000004"]
    e, pi = reg.create("Garage Pi")
    assert reg.check(pi, "!a0000006") == "ok" and reg.check(pi, "!a0000007") == "other-station"
    reg.set_phone(e["id"], True)                                       # an existing pairing may become a phone's
    assert reg.check(pi, "!a0000007") == "ok"
    with pytest.raises(ValueError):
        reg.set_phone(e["id"], False)                                  # never below what it already logs


def test_forgetting_a_phones_radio_lets_another_phone_take_it_over(hub):
    # a radio handed from one phone to another: Forget takes it off the first phone's pairing (which keeps its other
    # radios), and the second phone may then claim it (its owner record once stayed with the first pairing: refused)
    req, _, _ = hub
    first = pairing.parse_code(req("POST", "/api/hub/pair", {"label": "Pixel A", "phone": True})[1]["code"])
    second = pairing.parse_code(req("POST", "/api/hub/pair", {"label": "Pixel B", "phone": True})[1]["code"])
    assert _report(req, first["token"], "!a0000001")[0] == 200
    assert _report(req, first["token"], "!a0000002")[0] == 200
    assert _report(req, second["token"], "!a0000002")[0] != 200                # the first phone owns it
    req("POST", "/api/hub/station", {"action": "forget", "station": "!a0000002"})
    assert _report(req, second["token"], "!a0000002") == (200, {"ok": True})   # handed over
    assert _report(req, first["token"], "!a0000001") == (200, {"ok": True})    # the first phone keeps its other radio
    assert _report(req, first["token"], "!a0000002")[0] != 200                 # and can't take it back


def test_a_phone_adds_a_second_radio_on_its_one_code(hub):
    req, _, _ = hub
    d = req("POST", "/api/hub/pair", {"label": "Pixel", "phone": True})[1]
    c = pairing.parse_code(d["code"])
    result, _ = pairing.test_hubs(c["hubs"], c["token"], "!a0000001")
    assert _report(req, c["token"], "!a0000001") == (200, {"ok": True})
    assert _report(req, c["token"], "!a0000002") == (200, {"ok": True})   # a second radio, same code
    st, hello = req("POST", "/api/ingest/hello", b"{}", {"Authorization": f"Bearer {c['token']}",
                                                          "X-Lorakeet-Station": "!a0000002"})
    assert st == 200 and hello["stations"] == ["!a0000001", "!a0000002"] and hello["maxStations"] == 4
    rows = {s["id"]: s for s in req("GET", "/api/hub")[1]["stations"]}
    assert rows["!a0000001"]["pairing"]["id"] == rows["!a0000002"]["pairing"]["id"] == d["id"]
    assert rows["!a0000002"]["pairing"]["stations"] == 2
    # a radio another source owns is still refused: a phone's code can't take over a station
    d2 = req("POST", "/api/hub/pair", {"label": "Other phone", "phone": True})[1]
    c2 = pairing.parse_code(d2["code"])
    assert _report(req, c2["token"], "!a0000001")[0] == 409
    # revoking the phone's pairing stops all its radios
    req("POST", "/api/hub/station", {"action": "revoke", "pairing": d["id"]})
    assert _report(req, c["token"], "!a0000002")[0] == 401


def test_a_phone_proves_its_pairing_and_the_hub_proves_itself(hub):
    """A phone's hello can go without the token (a café device at the hub's LAN address learns nothing), and the
    hub's answer proves it holds the same pairing: only then does the phone send its token."""
    req, _, _ = hub
    d = req("POST", "/api/hub/pair", {"label": "Pixel", "phone": True})[1]
    c = pairing.parse_code(d["code"])
    th = hashlib.sha256(c["token"].encode()).hexdigest()
    nonce = "0" * 31 + "1"
    mac = pairing.proof_mac(th, "hello", nonce, "!a0000001")
    st, hello = req("POST", "/api/ingest/hello", b"{}", {"Authorization": f"Lorakeet-Proof {nonce}:{mac}",
                                                          "X-Lorakeet-Station": "!a0000001"})
    assert st == 200 and hello["proof"] == pairing.proof_mac(th, "hub", nonce, "!a0000001")
    assert hello["maxStations"] == 4 and c["token"] not in json.dumps(hello)
    # the station is part of the proof: the same proof for another station is refused
    st, _ = req("POST", "/api/ingest/hello", b"{}", {"Authorization": f"Lorakeet-Proof {nonce}:{mac}",
                                                     "X-Lorakeet-Station": "!a0000002"})
    assert st == 401
    # a made-up proof, and a malformed header
    st, _ = req("POST", "/api/ingest/hello", b"{}", {"Authorization": f"Lorakeet-Proof {nonce}:{'f' * 64}",
                                                     "X-Lorakeet-Station": "!a0000001"})
    assert st == 401
    assert req("POST", "/api/ingest/hello", b"{}", {"Authorization": "Lorakeet-Proof xyz",
                                                    "X-Lorakeet-Station": "!a0000001"})[0] == 400
    # a revoked pairing's proof gets the same refusal as its token
    req("POST", "/api/hub/station", {"action": "revoke", "pairing": d["id"]})
    assert req("POST", "/api/ingest/hello", b"{}", {"Authorization": f"Lorakeet-Proof {nonce}:{mac}",
                                                    "X-Lorakeet-Station": "!a0000001"})[0] == 401
    # proofs are only for hello: ingest itself still needs the token
    assert _report(req, f"Lorakeet-Proof {nonce}:{mac}", "!a0000001")[0] == 401


def test_a_radio_taken_over_after_a_revoke_shows_its_new_pairing(hub):
    req, _, _ = hub
    old = pairing.parse_code(req("POST", "/api/hub/pair", {"label": "Old phone", "phone": True})[1]["code"])
    assert _report(req, old["token"], "!a0000001")[0] == 200
    d = req("POST", "/api/hub/pair", {"label": "New phone", "phone": True})[1]
    new = pairing.parse_code(d["code"])
    assert _report(req, new["token"], "!a0000001")[0] == 409             # the old pairing is live: it keeps the radio
    old_id = next(s["pairing"]["id"] for s in req("GET", "/api/hub")[1]["stations"] if s["id"] == "!a0000001")
    req("POST", "/api/hub/station", {"action": "revoke", "pairing": old_id})
    assert _report(req, new["token"], "!a0000001")[0] == 200             # revoked: the new one takes it over
    row = next(s for s in req("GET", "/api/hub")[1]["stations"] if s["id"] == "!a0000001")
    assert row["pairing"]["id"] == d["id"] and not row["pairing"]["revoked"]


def test_a_claim_whose_pairing_bind_fails_is_released(hub, monkeypatch):
    """Two requests racing for a pairing's last free slot: the one whose bind fails must not leave the station owned
    by a pairing that doesn't list it (second-opinion security review, 2026-11-26)."""
    req, _, _ = hub
    d = req("POST", "/api/hub/pair", {"label": "Pixel", "phone": True})[1]
    c = pairing.parse_code(d["code"])
    real_bind = pairing.Pairings.bind
    monkeypatch.setattr(pairing.Pairings, "bind", lambda self, pid, station=None, hub=None: False)  # lost the race
    assert _report(req, c["token"], "!a0000003")[0] == 403
    monkeypatch.setattr(pairing.Pairings, "bind", real_bind)
    # the station isn't stuck: another pairing can still take it
    d2 = req("POST", "/api/hub/pair", {"label": "Garage Pi"})[1]
    c2 = pairing.parse_code(d2["code"])
    assert _report(req, c2["token"], "!a0000003") == (200, {"ok": True})
