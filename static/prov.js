"use strict";
/* Provenance badges: where a displayed value came from. Shared by every page.
   reported - a field the protocol, firmware or node sent us
   observed - something this dashboard measured or recorded itself
   inferred - computed or estimated from other values
   unknown  - nothing recorded for it */
const PROV = {
  reported: ["R", "Reported: a value the protocol, firmware or node itself sent."],
  observed: ["O", "Observed: measured or recorded by this dashboard (times, counts, our radio's signal readings)."],
  inferred: ["I", "Inferred: computed or estimated from other values, not reported directly."],
  unknown: ["?", "Unknown: nothing was recorded for this."],
};
function prov(kind, note) {
  const p = PROV[kind] || PROV.unknown;
  const t = note ? `${p[1]} ${note}` : p[1];
  return `<span class="prov prov-${kind in PROV ? kind : "unknown"}" title="${t.replace(/"/g, "&quot;")}" aria-label="${p[1].split(":")[0]}">${p[0]}</span>`;
}
// Live updates: ONE event stream per page, and none while the tab is hidden. Browsers allow only 6 connections
// to a site across all of its tabs, and an open stream holds one for good: with a few Lorakeet tabs open (the
// map page used to hold two), every new request queued behind them and pages "stopped loading" until a tab
// closed. Pages register listeners here instead of opening their own EventSource; onReopen callbacks run when
// the stream comes back after the tab was hidden, so the page can catch up on what it missed.
window.lkEvents = (() => {
  const handlers = new Map(), reopen = [], errors = [];
  let es = null, hideT = null, opened = document.hidden;  // a page that starts hidden catches up when first shown
  function open() {
    if (es) return;
    es = new EventSource("/api/events");
    for (const [type, fns] of handlers) for (const fn of fns) es.addEventListener(type, fn);
    es.onerror = (e) => errors.forEach((f) => f(e));
    if (opened) reopen.forEach((f) => f());
    opened = true;
  }
  function close() { if (es) { es.close(); es = null; } }
  document.addEventListener("visibilitychange", () => {
    clearTimeout(hideT);
    if (document.hidden) hideT = setTimeout(close, 15000); else open();
  });
  addEventListener("pagehide", close);
  const api = {
    on(type, fn) {
      if (!handlers.has(type)) handlers.set(type, []);
      handlers.get(type).push(fn);
      if (es) es.addEventListener(type, fn); else if (!document.hidden) open();
      return api;
    },
    onReopen(fn) { reopen.push(fn); return api; },
    onError(fn) { errors.push(fn); return api; },
  };
  return api;
})();

// Key warning badge (keyflags.py): a radio whose public key is on Meshtastic's known-weak list, or shared with
// other radios. flag = describe()/node_json's keyFlag ({kind, with}), or just the kind string.
const KEY_FLAG = {
  compromised: ["Compromised key", "Its public key is on Meshtastic's list of known weak keys: anyone can read direct messages to it and pretend to be it. Regenerating the key on the device fixes it."],
  shared: ["Shared key", "Several radios announce this same public key (a cloned device or copied settings): they can read each other's direct messages and pretend to be each other."],
};
function keyBadge(flag, opts = {}) {
  const kind = typeof flag === "string" ? flag : flag?.kind;
  if (!KEY_FLAG[kind]) return "";
  const n = typeof flag === "object" ? (flag.with || []).length : 0;
  // a weak key on several radios: the firmware problem (keyflags.WEAK_SHARED_WHY), not a copied config
  const t = KEY_FLAG[kind][1] + (n ? (kind === "compromised"
    ? ` The same weak key is on ${n} other radio${n > 1 ? "s" : ""}: a firmware problem, not a copied config.`
    : ` Shared with ${n} other radio${n > 1 ? "s" : ""}.`) : "");
  return `<span class="kf-badge kf-${kind}" title="${t.replace(/"/g, "&quot;")}" aria-label="${KEY_FLAG[kind][0]}">⚠${opts.short ? "" : ` ${KEY_FLAG[kind][0]}`}</span>`;
}
// Damaged-packet badge (corruption.py): a "radio" that's probably a damaged copy of another radio's packet, or a
// packet that probably arrived damaged. flag = {confidence, why, original?}. Inferred, so it says "probably".
const DAMAGE_LABEL = { certain: "Damaged packet", likely: "Probably a damaged packet", possible: "Possibly damaged" };
function damageBadge(flag, opts = {}) {
  if (!flag || !DAMAGE_LABEL[flag.confidence]) return "";
  const t = `${DAMAGE_LABEL[flag.confidence]} (inferred): ${flag.why}`;
  return `<span class="kf-badge dmg-badge dmg-${flag.confidence}" title="${t.replace(/"/g, "&quot;")}" aria-label="${DAMAGE_LABEL[flag.confidence]}">≈${opts.short ? "" : ` ${DAMAGE_LABEL[flag.confidence]}`}</span>`;
}
// "2.8" tag (nodeids.py): the radio's node number is crc32 of its key, which only firmware 2.8+ does.
const V28_TIP = "Likely firmware 2.8: its node number is derived from its public key, which only 2.8 and later do. (Radios still on 2.7 or earlier, or whose key we haven't heard, can't be told apart.)";
const v28Tag = (on) => (on ? `<span class="tag v28" title="${V28_TIP}">2.8</span>` : "");
const keyFlagText = (flag) => (KEY_FLAG[flag?.kind || flag] || [])[1] || "";
// Listening station: which station's data the analytics pages show (?station=). Empty = the radio this
// server logs from. Pages that show per-station data opt in with <body data-station-picker>; the picker
// appears in their top bar only when more than one station has logged anything.
window.LK_STATION = (() => { try { return localStorage.getItem("meshdash.station") || ""; } catch { return ""; } })();
const stationQS = () => (window.LK_STATION ? `&station=${encodeURIComponent(window.LK_STATION)}` : "");
(async () => {
  if (!("stationPicker" in document.body.dataset)) return;
  let d;
  try { d = await fetch("/api/stations").then((r) => r.json()); } catch { return; }
  const list = d.stations || [];
  const forget = () => { try { localStorage.removeItem("meshdash.station"); } catch { /* storage blocked */ } };
  if (window.LK_STATION && window.LK_STATION !== "*" && !list.some((s) => s.id === window.LK_STATION)) { forget(); location.reload(); return; }
  if (list.length < 2) return;
  const sel = document.createElement("select");
  sel.className = "stationpick";
  sel.setAttribute("aria-label", "Listening station");
  sel.title = "Which listening station's data to show";
  sel.innerHTML = list.map((s) => `<option value="${s.id}">${(s.name || s.id).replace(/[<&>"]/g, "")}${s.current ? " (this PC)" : ""}</option>`).join("") +
    `<option value="*">All stations (combined)</option>`;
  sel.value = window.LK_STATION || d.current || list[0].id;
  sel.addEventListener("change", () => {
    try {
      if (sel.value === d.current) localStorage.removeItem("meshdash.station");
      else localStorage.setItem("meshdash.station", sel.value);
    } catch { /* storage blocked: the choice lasts this page only */ }
    location.reload();
  });
  const bar = document.querySelector(".topbar");
  const anchor = bar.querySelector(".pagenav");
  anchor ? anchor.after(sel) : bar.append(sel);
})();

// Install settings the pages need (map fallback center, featured base station). Shared by every page.
window.LK_CFG = { map: { center: [], zoom: 10 }, base: {} };

// Map tiles for every map on every page. Default "osm": the OpenStreetMap standard tiles (dark mode = the same
// tiles through a CSS filter, .lk-dark-tiles in app.css) and OpenTopoMap terrain; both keyless and free with
// attribution for light use (tile.openstreetmap.org's usage policy applies). CARTO's styles now need an API
// key (they return an "API KEY REQUIRED" image), so they're not used. [map] tiles = "esri" uses Esri's tiles
// instead (their terms apply), the only option with imagery: Satellite, and Hybrid (the imagery with roads and place
// labels on top).
// kind: "light" | "dark" | "topo" | "sat" | "hybrid"; "sat" and "hybrid" are null when there's no imagery provider.
const OSM_A = '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors';
window.lkTilesProvider = () => (window.LK_CFG?.map?.tiles === "esri" ? "esri" : "osm");
window.lkTiles = (kind) => {
  if (lkTilesProvider() === "esri") {
    const e = (svc, a, opts) => L.tileLayer(`https://server.arcgisonline.com/ArcGIS/rest/services/${svc}/MapServer/tile/{z}/{y}/{x}`, { maxZoom: 19, attribution: a, ...opts });
    // The imagery tiles (Satellite, and the base under Hybrid's roads) carry .lk-imagery: the tone filter in
    // app.css that lifts World_Imagery out of the washed-out look it has from z12 in
    const imagery = () => e("World_Imagery", "Imagery © Esri, Maxar, Earthstar Geographics", { className: "lk-imagery" });
    return {
      light: () => e("Canvas/World_Light_Gray_Base", "Tiles © Esri — Esri, HERE, Garmin, © OSM contributors"),
      dark: () => e("Canvas/World_Dark_Gray_Base", "Tiles © Esri — Esri, HERE, Garmin, © OSM contributors"),
      topo: () => e("World_Topo_Map", "Tiles © Esri — Esri, HERE, Garmin, USGS, © OSM contributors"),
      sat: imagery,
      // Hybrid: satellite imagery with Esri's road and place-label reference services drawn over it; the reduced
      // opacity keeps those overlays lighter than the imagery under them, and the roads go through the
      // #lk-thin-roads filter (index.html, .lk-thin-roads in app.css) to take the stroke weight down a notch —
      // the tiles are raster, so a filter on their alpha is as near to thinner lines as they come
      hybrid: () => L.layerGroup([
        imagery(),
        e("Reference/World_Transportation", "Roads © Esri — Esri, HERE, Garmin, © OSM contributors", { opacity: 0.4, className: "lk-thin-roads" }),
        e("Reference/World_Boundaries_and_Places", "Places © Esri — Esri, HERE, Garmin", { opacity: 0.8 }),
      ]),
    }[kind]();
  }
  const osm = (className) => L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png",
    { maxZoom: 19, attribution: OSM_A, className });
  return {
    light: () => osm(""),
    dark: () => osm("lk-dark-tiles"),
    topo: () => L.tileLayer("https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png",
      { maxZoom: 17, attribution: `Map data: ${OSM_A}, SRTM | Map style: © <a href="https://opentopomap.org">OpenTopoMap</a> (CC-BY-SA)` }),
    sat: () => null,
    hybrid: () => null,
  }[kind]();
};
// the plain background map for the current colour scheme
window.lkBaseTiles = () => lkTiles(matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
window.LK_CFG_READY = fetch("/api/config").then((r) => r.json()).then((c) => (window.LK_CFG = c)).catch(() => window.LK_CFG);
// Where to look before any node has shared a position: configured center, else a world view.
function fallbackView() {
  const m = window.LK_CFG.map || {};
  return m.center && m.center.length === 2 ? [m.center, m.zoom || 10] : [[20, 0], 2];
}

// View-only mode for devices other than the dashboard PC: hide controls the server would refuse. With a
// password set, the tag is a link to log in; a device that logged in gets a log-out link instead.
(async () => {
  try {
    const w = await fetch("/api/whoami").then((r) => r.json());
    const bar = document.querySelector(".topbar");
    const brand = bar?.querySelector(".brand");
    if (brand && w.version) brand.title = `Lorakeet ${w.version}`;
    // the Radio page (settings, channels, backups) is for the dashboard computer only
    if (w.demo) {  // server.py --demo: a made-up mesh, never anyone's real data
      document.documentElement.classList.add("demo");
      bar?.insertAdjacentHTML("beforeend", '<span class="rotag demo" title="A made-up mesh around Portland, Oregon: every radio, name, message and position is invented. Nothing here is logged from a radio.">demo data</span>');
    }
    const nav = bar?.querySelector(".pagenav");
    if (w.access === "full" && !nav?.querySelector('a[href="/settings.html"]')) nav?.insertAdjacentHTML("beforeend", '<a href="/settings.html">Settings</a>');
    if (w.access === "full" && !w.login?.loggedIn && !w.demo) nav?.insertAdjacentHTML("beforeend", '<a href="/radio.html">Radio</a><a href="/stations.html">Stations</a>');
    if (w.paused) {  // logging paused from the tray icon (or here): say so on every page
      bar?.insertAdjacentHTML("beforeend", `<span class="rotag paused" title="Lorakeet has let go of the radio: nothing is being logged.">logging paused${w.readOnly ? "" : ' · <button class="linkbtn" id="lkResume">resume</button>'}</span>`);
      document.getElementById("lkResume")?.addEventListener("click", async () => {
        await fetch("/api/logging", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ paused: false }) }).catch(() => {});
        location.reload();
      });
    }
    if (w.readOnly) {
      document.documentElement.classList.add("readonly");
      bar?.insertAdjacentHTML("beforeend", w.login?.enabled
        ? '<a class="rotag" href="/login.html" title="Viewing from another device. Log in to send, run traceroutes and change settings.">view only · log in</a>'
        : '<span class="rotag" title="Viewing from another device: sending, traceroutes and settings only work on the dashboard PC.">view only</span>');
    } else if (w.login?.loggedIn) {
      bar?.insertAdjacentHTML("beforeend", '<button class="rotag linkbtn" id="lkLogout" title="Logged in from this device: full access">log out</button>');
      document.getElementById("lkLogout").onclick = async () => {
        await fetch("/api/logout", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }).catch(() => {});
        location.replace(w.login.lan === "login" ? "/login.html" : location.href);
      };
    }
  } catch { /* server restarting */ }
})();

function provLegend() {
  return `<span class="provlegend">${Object.keys(PROV).map((k) => `${prov(k)} ${PROV[k][1].split(":")[0].toLowerCase()}`).join("&ensp;")}</span>`;
}
