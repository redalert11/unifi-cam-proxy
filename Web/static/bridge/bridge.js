// UniFi Bridge GUI: Status, the cameras list, camera detail, the add-camera wizard, sensors, modules and logs.
// Hash routes: #/ (Status; #/health opens it too)  #/cameras  #/camera/<settings file>[/settings|/streams|/logs]  #/add  #/sensors  #/modules  #/logs
const view = document.getElementById("view");
const POLL_MS = 3000;
let timers = [];

// ---------- helpers ----------
async function api(path, opts = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  const text = await res.text();
  let data = text;
  try { data = text ? JSON.parse(text) : null; } catch { /* plain text */ }
  if (!res.ok) {
    const msg = (data && data.detail) || text || res.statusText;
    throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
  }
  return data;
}

function h(tag, attrs = {}, ...kids) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) {
    if (kid == null || kid === false) continue;
    node.appendChild(typeof kid === "string" || typeof kid === "number" ? document.createTextNode(String(kid)) : kid);
  }
  return node;
}

let toastTimer = null;
function toast(msg, kind = "info") {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.className = `toast${kind === "error" ? " error" : ""}`;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, kind === "error" ? 6000 : 2500);
}

// Human-readable wait (DESIGN.md §7): 45 s, 2 min, 1 min 20 s.
const fmtWait = (s) => (s < 60 ? `${s} s` : (s % 60 ? `${Math.floor(s / 60)} min ${s % 60} s` : `${s / 60} min`));

// Light or dark (DESIGN.md §2): index.html sets data-mode before the first paint from the saved choice or the
// system's; the rail's Theme control changes and saves it. "Auto" follows the system, also when it changes.
const MODE_KEY = "bridge-mode";
const darkQuery = window.matchMedia ? matchMedia("(prefers-color-scheme: dark)") : null;
function savedMode() {
  try { return localStorage.getItem(MODE_KEY) || "auto"; } catch { return "auto"; }
}
function applyMode(choice = savedMode()) {
  const mode = choice === "light" || choice === "dark" ? choice : darkQuery?.matches ? "dark" : "light";
  document.documentElement.setAttribute("data-mode", mode);
  document.querySelectorAll("#modePick button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.mode === choice)));
}
function setupMode() {
  document.querySelectorAll("#modePick button").forEach((b) => b.addEventListener("click", () => {
    try { localStorage.setItem(MODE_KEY, b.dataset.mode); } catch { /* not saved; this page still switches */ }
    applyMode(b.dataset.mode);
  }));
  darkQuery?.addEventListener?.("change", () => { if (savedMode() === "auto") applyMode("auto"); });
  applyMode();
}

function every(fn, ms = POLL_MS) {
  fn();
  timers.push(setInterval(fn, ms));
}

function pill(state) {
  return h("span", { class: `pill ${state.cls}` }, h("span", { class: "dot", "aria-hidden": "true" }), state.text);
}

// The camera itself gives no video (docs/source-health.md). A Bridge that does not send `source` never says so.
const sourceGone = (cam) => !!cam.running && cam.source?.online === false;
const goneSince = (cam) => (cam.source.since == null ? "" : `since ${new Date(cam.source.since * 1000).toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" })}`);
const NOT_ANSWERING = "Camera not answering";
const GONE_HELP = "Check the camera's power and network. The Bridge reconnects by itself when the camera answers again.";

function camState(cam, slot) {
  if (!cam.running) return cam.last_error ? { text: "Failed", cls: "bad" } : { text: "Stopped", cls: "off" };
  if (sourceGone(cam)) return { text: NOT_ANSWERING, cls: "bad" };
  if (cam.connected) return { text: "Connected", cls: "ok" };
  if (slot === cam.settings) return { text: "Waiting for adoption", cls: "warn" };
  return { text: "Connecting", cls: "warn" };
}

const camLabel = (cam) => cam.name || cam.settings.replace(/_Settings\.json$/, "");
const fmtRate = (bps) => (!bps ? "–" : bps >= 1e6 ? `${(bps / 1e6).toFixed(bps % 1e6 ? 1 : 0)} Mb/s` : `${Math.round(bps / 1000)} kb/s`);
const fmtSize = (c) => (c.width && c.height ? `${c.width}×${c.height}` : "–");

function icon(path) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("width", "16"); svg.setAttribute("height", "16"); svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none"); svg.setAttribute("stroke", "currentColor"); svg.setAttribute("stroke-width", "2.2");
  svg.setAttribute("stroke-linecap", "round"); svg.setAttribute("stroke-linejoin", "round"); svg.setAttribute("aria-hidden", "true");
  const p = document.createElementNS("http://www.w3.org/2000/svg", "path");
  p.setAttribute("d", path);
  svg.appendChild(p);
  return svg;
}

async function startStop(cam, action) {
  try {
    await api(`/api/cameras/${encodeURIComponent(cam.settings)}/${action}`, { method: "POST" });
    toast(`${camLabel(cam)}: ${{ start: "started", stop: "stopped", restart: "restarted, settings re-synced with Protect" }[action] || action}`);
  } catch (err) {
    toast(`${camLabel(cam)}: ${err.message}`, "error");
  }
}

// ---------- modules: shared state (docs/modules.md) ----------
let modules = null; // the last answer of GET /api/modules; null until the Bridge has answered
let moduleWrites = 0;
const findModule = (id) => (modules || []).find((m) => m.id === id);
const moduleOn = (id) => !!findModule(id)?.enabled;
const why = (err) => (err instanceof TypeError ? "The Bridge did not answer" : err.message);

function setModules(list) {
  modules = list;
  document.querySelector('[data-nav="sensors"]').hidden = !moduleOn("sensors");
}

async function loadModules() {
  const before = moduleWrites;
  const res = await api("/api/modules");
  if (before === moduleWrites) setModules(res.modules || []); // else a switch changed meanwhile: this answer is old
}

async function switchModule(id, enabled) {
  moduleWrites += 1;
  try {
    const entry = await api(`/api/modules/${encodeURIComponent(id)}`, { method: "POST", body: JSON.stringify({ enabled }) });
    setModules(modules.map((m) => (m.id === id ? entry : m)));
    return entry;
  } finally {
    moduleWrites += 1;
  }
}

// A switch that stays focusable while it works. change(on) does the work; the caller sets `checked` afterwards.
function switchInput(label, change) {
  const input = h("input", { type: "checkbox", role: "switch", class: "switch", "aria-label": label, onclick: async (ev) => {
    if (input.getAttribute("aria-busy") === "true") { ev.preventDefault(); return; }
    input.setAttribute("aria-busy", "true");
    try { await change(input.checked); } finally { input.removeAttribute("aria-busy"); }
  } });
  return input;
}

// ---------- header ----------
// The Bridge version under the name, and on the right how the cameras' connection to Protect stands. Protect does
// not tell a camera its own version, so the line says connected or not, and where Protect is in its tooltip.
function drawProtect(cams) {
  const running = cams.filter((c) => c.running);
  const connected = running.filter((c) => c.connected).length;
  const [cls, text] = !cams.length ? ["off", "Protect: no cameras yet"]
    : !running.length ? ["off", "Protect: no camera running"]
      : connected === running.length ? ["ok", "Protect connected"]
        : connected ? ["warn", `Protect: ${connected} of ${running.length} cameras connected`]
          : ["bad", "Protect not connected"];
  const line = document.getElementById("protectLine");
  if (line.dataset.state === `${cls}|${text}`) return;
  line.dataset.state = `${cls}|${text}`;
  line.replaceChildren(h("span", { class: `dot ${cls}`, "aria-hidden": "true" }), h("span", { text }));
}

async function refreshHeader() {
  const mods = loadModules().catch(() => { /* the navigation keeps what it shows */ });
  api("/api/cameras").then((res) => drawProtect(res.cameras || [])).catch(() => { /* keeps what it shows */ });
  let sys = null;
  try {
    sys = await api("/api/bridge/system");
    document.getElementById("versionLine").textContent = sys.version ? `v${sys.version}` : "–";
    document.getElementById("protectLine").title = sys.protect ? `Protect at ${sys.protect}` : "";
  } catch { /* keeps what it shows */ }
  await mods; // a caller that draws next (Status) has the modules too, whichever answer came first
  return sys;
}

// ---------- cameras list (#/cameras) ----------
// One row per camera. The running state comes from /api/cameras (every 3 s), the live figures from the health
// answer (every 5 s), what the camera is from /api/bridge/cameras (every 30 s). Rows are kept between polls and
// changed in place, so a poll never takes the focus from a button.
const SOURCE_KIND = { player: "Video player", testpattern: "Test pattern", exec: "Command" };
const sourceLabel = (kind) => (!kind ? "–" : SOURCE_KIND[kind] || `${kind}://`);
const simulated = (kind) => kind === "player" || kind === "testpattern";
// Change a node only when what it shows changes.
function put(node, value, fn) {
  const s = JSON.stringify(value);
  if (node.dataset.drawn === s) return;
  node.dataset.drawn = s;
  fn();
}

function renderCameras() {
  const lead = h("p", { class: "subline", text: "Loading…" });
  const problem = h("p", { class: "err", role: "alert" });
  const tbody = h("tbody");
  const listCard = h("section", { "aria-label": "Camera list", hidden: true },
    h("div", { class: "tablewrap" },
      h("table", { class: "camtable" },
        h("thead", {}, h("tr", {},
          h("th", { scope: "col", style: "width:24%", text: "Camera" }), h("th", { scope: "col", style: "width:16%", text: "Protect" }),
          h("th", { scope: "col", style: "width:14%", text: "Streams" }), h("th", { scope: "col", style: "width:14%", text: "Detection" }),
          h("th", { scope: "col", style: "width:18%", text: "Source" }),
          h("th", { scope: "col", style: "width:14%" }, h("span", { class: "sr", text: "Actions" })))),
        tbody)));
  const empty = h("section", { class: "emptybox", "aria-labelledby": "empty-h", hidden: true },
    h("h2", { id: "empty-h", text: "No cameras yet" }),
    h("p", { text: "Add a camera and it shows up in Protect as a UniFi camera. The Bridge looks for ONVIF cameras on your network, or you enter a stream address yourself." }),
    h("a", { class: "btn", href: "#/add" }, "Add your first camera"));

  view.replaceChildren(
    pageHead("Cameras", lead, h("a", { class: "btn primary", href: "#/add" }, icon("M12 5v14M5 12h14"), "Add camera")),
    problem, listCard, empty,
    h("section", { class: "infocard", "aria-labelledby": "how-h" },
      h("h2", { id: "how-h", text: "How cameras reach Protect" }),
      h("p", { text: "Each camera here shows up in Protect as a UniFi camera, at this Bridge's address. A new camera waits for adoption: open Protect, find it under UniFi Devices and press Adopt. One camera can wait at a time." })),
  );

  const rows = new Map(); // settings file -> row
  let last = null, health = null, info = {};

  function camRow(file) {
    const link = h("a", { class: "camname", href: `#/camera/${encodeURIComponent(file)}` });
    const what = h("span", { class: "sub" });
    const narrow = h("div", { class: "narrowonly" });
    const state = h("div");
    const err = h("div", { class: "err" });
    const streams = h("span"), sizes = h("span", { class: "sub" });
    const detect = h("span", { class: "num" }), detectSub = h("span", { class: "sub" });
    const source = h("span", { class: "mono" }), sourceSub = h("span", { class: "sub" });
    const actions = h("div", { class: "rowactions" });
    const node = h("tr", {},
      h("th", { scope: "row" }, link, what, narrow),
      h("td", {}, state, err),
      h("td", {}, streams, sizes),
      h("td", {}, detect, detectSub),
      h("td", {}, source, sourceSub),
      h("td", { class: "actionscell" }, actions));
    const text = (el, value) => { if (el.textContent !== value) el.textContent = value; };

    function draw(cam, hc, inf) {
      const label = camLabel(cam);
      const slot = last.adoption_slot;
      const gone = sourceGone(cam);
      const st = camState(cam, slot);
      text(link, label);
      const model = cam.model || inf?.model;
      const sim = simulated(inf?.sourceKind);
      text(what, sim ? `Simulated camera${model ? ` · shown as ${model}` : ""}` : model ? `Shown as ${model}` : "");
      const since = gone ? goneSince(cam)
        : st.cls === "ok" && hc?.protect?.connectedFor != null ? `for ${fmtAge(hc.protect.connectedFor)}` : "";
      put(state, [st, since, gone], () => {
        state.className = gone ? "wideonly" : "";
        state.replaceChildren(...[pill(st), since ? h("span", { class: "sub", text: since }) : null].filter(Boolean));
      });
      put(narrow, [gone, st, since], () => narrow.replaceChildren(...(gone ? [pill(st), since ? h("span", { class: "sub", text: since }) : null] : []).filter(Boolean)));
      text(err, !cam.running && cam.last_error ? cam.last_error : "");

      const chans = hc?.channels || [];
      text(streams, !cam.running ? "–" : chans.length ? `${chans.filter(streamSending).length} of ${chans.length} sending` : "–");
      text(sizes, (inf?.channels || []).filter((c) => c.height).map((c) => `${c.height}p`).join(" · "));
      const det = hc?.frigate || {};
      const on = inf ? !!inf.frigate?.enabled : det.level != null && det.level !== "off";
      text(detect, !on ? "Off" : cam.running && det.detectionFps != null ? `${det.detectionFps} fps` : cam.running ? "–" : "On");
      text(detectSub, on ? "Frigate" : "");
      text(source, sourceLabel(inf?.sourceKind));
      const audio = inf?.audio || {};
      text(sourceSub, !inf ? "" : inf.sourceKind === "player" ? "clips or test pattern"
        : ["video", audio.mic ? "sound" : null, audio.speaker ? "talk-back" : null].filter(Boolean).join(", ").replace(/^video$/, "video only"));

      // Start, Stop, Restart and Remove are on the camera page only (docs/gui-refresh.md, "Cameras").
      put(actions, [label], () => actions.replaceChildren(
        h("a", { class: "btn sm", href: `#/camera/${encodeURIComponent(cam.settings)}`, "aria-label": `Open ${label}` }, "Open")));
    }
    return { node, draw };
  }

  function draw() {
    if (!last) return;
    const cams = last.cameras || [];
    drawProtect(cams);
    const connected = cams.filter((c) => c.running && c.connected).length;
    const waiting = cams.find((c) => c.settings === last.adoption_slot);
    lead.textContent = !cams.length ? "No cameras yet"
      : [plural(cams.length, "camera"), `${connected} connected to Protect`, waiting ? `${camLabel(waiting)} is waiting for adoption` : null].filter(Boolean).join(" · ");
    listCard.hidden = !cams.length;
    empty.hidden = !!cams.length;
    const order = cams.map((c) => c.settings);
    for (const key of [...rows.keys()]) if (!order.includes(key)) rows.delete(key);
    for (const key of order) if (!rows.has(key)) rows.set(key, camRow(key));
    put(tbody, order, () => tbody.replaceChildren(...order.map((k) => rows.get(k).node)));
    const byFile = Object.fromEntries((health?.cameras || []).map((c) => [c.settings, c]));
    for (const cam of cams) rows.get(cam.settings).draw(cam, byFile[cam.settings], info[cam.settings]);
  }

  async function load() {
    try {
      last = await api("/api/cameras");
      problem.textContent = "";
      draw();
    } catch (err) {
      problem.textContent = `Could not load cameras: ${why(err)}`;
      if (!last) lead.textContent = "";
    }
  }
  async function loadHealth() {
    try { health = await api("/api/bridge/health"); } catch { health = null; }
    draw();
  }
  async function loadInfo() {
    try {
      const res = await api("/api/bridge/cameras");
      info = Object.fromEntries((res.cameras || []).map((c) => [c.settings, c]));
    } catch { /* an older Bridge: the rows go without it */ }
    draw();
  }

  every(load);
  every(loadHealth, STATUS_POLL_MS);
  every(loadInfo, 30000);
}

// ---------- camera page (#/camera/<settings file>[/<tab>]) ----------
// A header (name, state, what the camera is) and four tabs, each its own link: Overview (snapshot, the connection to
// Protect with Start, Stop, Restart and Remove, PTZ, audio, doorbell, detections, simulation), Settings (roadmap step
// 8; until its backend exists the tab says so), Streams and Logs (the camera's own log). A tab changes in place:
// the page is not drawn again, so the polls go on and the snapshot stays. Only the shown tab is polled, except the
// camera's detail, which the header needs.
const CAMERA_TABS = [["overview", "Overview"], ["settings", "Settings"], ["streams", "Streams"], ["logs", "Logs"]];
let cameraPage = null; // { filename, node, show(tab) } while a camera page is open

// "#/camera/<file>" or "#/camera/<file>/<tab>"; the file is URI-encoded, so it holds no "/".
function cameraRoute(hash) {
  if (!hash.startsWith("#/camera/")) return null;
  const [file, tab] = hash.slice("#/camera/".length).split("/");
  let filename = file;
  try { filename = decodeURIComponent(file); } catch { /* an old link with a raw % */ }
  return { filename, tab: CAMERA_TABS.some(([id]) => id === tab) ? tab : "overview" };
}
const cameraHref = (filename, tab = "overview") => `#/camera/${encodeURIComponent(filename)}${tab === "overview" ? "" : `/${tab}`}`;

const SCHEME_WORD = { rtsp: "RTSP", rtsps: "RTSP", rtmp: "RTMP", http: "HTTP", https: "HTTP", onvif: "ONVIF", hls: "HLS", homekit: "HomeKit" };
// What the camera is, in a few words: "RTSP camera at 192.0.2.10", "Test camera (video player)".
function cameraKind(kind, host) {
  if (kind === "player") return "Test camera (video player)";
  if (kind === "testpattern") return "Test camera (test pattern)";
  const word = !kind ? "Camera" : kind === "exec" ? "Camera read by a command"
    : `${SCHEME_WORD[kind] || kind[0].toUpperCase() + kind.slice(1)} camera`;
  return host ? `${word} at ${host}` : word;
}

function renderCamera(filename, firstTab = "overview") {
  let tab = firstTab;
  let detail = null;
  let health = null;  // this camera's entry in GET /api/bridge/health, null when the Bridge has none
  let info = null;    // this camera's entry in GET /api/bridge/cameras (sourceKind), null when the Bridge has none
  const labelOf = () => (detail ? detail.name || filename.replace(/_Settings\.json$/, "") : filename);

  // header
  const crumbName = h("span", { text: filename });
  const title = h("h1", { text: filename });
  const statusPill = h("span");
  const sinceText = h("span", { class: "muted small" });
  const sub = h("p", { class: "subline" });
  const goneNote = h("p", { class: "gonenote", role: "status" });
  const tabLinks = CAMERA_TABS.map(([id, text]) => h("a", { class: "tablink", href: cameraHref(filename, id), "data-tab": id }, text));
  const panels = Object.fromEntries(CAMERA_TABS.map(([id]) => [id, h("div", { class: "tabpanel", "data-panel": id })]));

  // overview
  const previewBox = h("div", { class: "preview" });
  const previewNote = h("span", { class: "muted small", text: "Snapshot refreshes every 5 s" });
  const seg = h("div", { class: "seg", role: "group", "aria-label": "Preview stream" });
  const connList = h("dl", { class: "kv" });
  const connNote = h("p", { class: "muted small" });
  const connErr = h("p", { class: "err wide", style: "margin:0" });
  const actions = h("div", { class: "btnrow camactions" });
  const ptzBox = h("div");
  const audioList = h("ul", { class: "list audiolist" });
  const simBox = h("div", { class: "simrows" });
  const aiBox = h("div", { class: "stack", style: "gap:10px" });
  const playerBox = h("div", { class: "stack", style: "gap:10px" });
  const playerStatus = h("p", { class: "small muted", "aria-live": "polite" });
  let channel = 0;

  // Doorbell (module `doorbell`): one switch per camera and a test ring. Drawn once, so a poll never takes the focus.
  let bellOn = null; // null until the Bridge has said it
  let bellBusy = false;
  let bellWrites = 0;
  const bellState = h("span");
  const bellErr = h("p", { class: "err", style: "margin:0;max-width:none" });
  const bellSwitch = switchInput("Doorbell for this camera", async (on) => {
    bellBusy = true; bellWrites += 1; bellErr.textContent = "";
    drawDoorbell(on ? "Switching on…" : "Switching off…");
    try {
      const res = await api(`/api/cameras/${encodeURIComponent(filename)}/doorbell`, { method: "POST", body: JSON.stringify({ enabled: on }) });
      bellOn = !!res.doorbell?.enabled;
      toast(`Doorbell ${bellOn ? "on" : "off"}${res.restarted ? "; the camera reconnects to Protect" : ""}`);
    } catch (err) {
      bellErr.textContent = `Could not switch the doorbell ${on ? "on" : "off"}: ${why(err)}`;
      toast(bellErr.textContent, "error");
    }
    bellBusy = false; bellWrites += 1;
    drawDoorbell();
  });
  const ringBtn = h("button", { type: "button", class: "btn sm", onclick: async () => {
    if (ringBtn.getAttribute("aria-busy") === "true") return;
    ringBtn.setAttribute("aria-busy", "true"); ringBtn.textContent = "Ringing…";
    try { await api(`/api/doorbell/ring?camera=${encodeURIComponent(filename)}`, { method: "POST" }); toast("Ring sent to Protect"); }
    catch (err) { toast(`Could not ring: ${why(err)}`, "error"); }
    ringBtn.removeAttribute("aria-busy"); ringBtn.textContent = "Ring once";
  } }, "Ring once");
  const ringNote = h("span", { class: "muted small" });
  const ringRow = h("div", { class: "btnrow", style: "align-items:center" }, ringBtn, ringNote);
  const bellCard = h("section", { class: "panel", "aria-labelledby": "bell-h", hidden: true },
    h("h2", { id: "bell-h", text: "Doorbell" }),
    h("div", { class: "stack", style: "gap:10px" },
      h("label", { class: "switchrow" }, bellSwitch,
        h("span", {}, bellState, h("span", { class: "muted small", style: "display:block", text: "The camera reconnects to Protect when you switch this." }))),
      bellErr, ringRow,
      h("p", { class: "muted small", text: "Ring once sends a test ring. Protect makes a ring event and runs your ring alarms. A real button cannot be connected yet." })));

  function drawDoorbell(working) {
    bellCard.hidden = !moduleOn("doorbell");
    if (bellBusy && !working) return;
    if (!working) bellSwitch.checked = !!bellOn;
    bellState.textContent = working || (bellOn == null ? "The Bridge does not say if this is on" : bellOn ? "On" : "Off");
    ringRow.hidden = !!working || !bellOn;
    const ready = !!(detail?.running && detail?.connected);
    ringBtn.disabled = !ready;
    ringNote.textContent = ready ? "" : "Wait until the camera is connected to Protect.";
  }

  panels.overview.append(h("div", { class: "cols" },
    h("div", { class: "stack" },
      h("section", { class: "snapshot", "aria-label": "Snapshot" }, h("div", { class: "previewbar" }, seg, previewNote), previewBox),
      h("section", { class: "panel", "aria-labelledby": "conn-h" },
        h("h2", { id: "conn-h", text: "Protect connection" }), connList, connNote, connErr, actions)),
    h("div", { class: "stack" },
      h("section", { class: "panel", "aria-labelledby": "ptz-h" }, h("h2", { id: "ptz-h", text: "PTZ" }), ptzBox),
      h("section", { class: "panel", "aria-labelledby": "audio-h" }, h("h2", { id: "audio-h", text: "Audio" }), audioList),
      bellCard,
      h("section", { class: "panel", "aria-labelledby": "ai-h" }, h("h2", { id: "ai-h", text: "Frigate detections" }), aiBox),
      h("section", { class: "panel", "aria-labelledby": "sim-h" }, h("h2", { id: "sim-h", text: "Simulate events" }), simBox),
      h("section", { class: "panel", "aria-labelledby": "player-h" }, h("h2", { id: "player-h", text: "Video player" }), playerBox))));

  // settings: roadmap step 8 (docs/roadmap.md); the tab says what comes until its backend exists
  const settingsName = h("span", { text: filename });
  panels.settings.append(h("section", { class: "panel soon", "aria-labelledby": "set-h" },
    h("h2", { id: "set-h", text: "Settings come in a later version" }),
    h("p", {}, "This tab will list every setting Protect has for ", settingsName,
      ": Protect's value, what the Bridge does with it (on the camera, by the Bridge, Protect's own, saved only or can't here), and a switch to offer it to Protect or not."),
    h("p", { class: "note", text: "Until then, change the camera's settings in Protect: open the camera there, then Settings. The Bridge follows what Protect sets." })));

  // streams
  const channelsBody = h("tbody");
  const streamsNote = h("p", { class: "muted small" });
  panels.streams.append(h("section", { class: "panel", "aria-labelledby": "streams-h" },
    h("div", { class: "cardtop" }, h("div", { class: "cardtitle" },
      h("h2", { id: "streams-h", text: "Streams to Protect" }),
      h("p", { class: "muted small", text: "Protect names High, Medium and Low once, at adoption, by width. Keep the three sizes different." }))),
    h("div", { class: "tablewrap" }, h("table", { class: "camtable streamtable" },
      h("thead", {}, h("tr", {}, ["Protect", "Source", "Size", "FPS", "Bitrate", "Codec", "Now"].map((t) => h("th", { scope: "col", text: t })))),
      channelsBody)),
    streamsNote));

  // logs: the camera's own log (wss.<MAC>), with the Logs page's filters
  const logs = logViewer({
    caption: "This camera's log lines",
    fileName: () => `${cleanName(labelOf()) || "camera"}-log`,
    active: () => tab === "logs" && !!detail,
    jobs: (want, say) => {
      if (!detail.mac) { say("This camera has no MAC address yet, so it has no log of its own."); return []; }
      return [["This camera's log", () => cameraLogRows(detail.mac)]];
    },
  });
  panels.logs.append(
    h("div", { class: "headrow end" },
      h("div", { class: "headtext" }, logs.lead,
        h("p", { class: "muted small" }, "Its connection to Protect and the messages each way. ", h("a", { href: "#/logs", text: "All logs" }))),
      h("div", { class: "btnrow" }, logs.actions)),
    ...logs.body);

  const node = h("div", { class: "campage" },
    h("div", { class: "crumbs" }, h("a", { href: "#/cameras" }, "Cameras"), h("span", { "aria-hidden": "true", text: "/" }), crumbName),
    h("div", { class: "headrow camhead" },
      h("div", { class: "headtext" }, h("div", { class: "titlerow" }, title, statusPill, sinceText), sub, goneNote)),
    h("nav", { class: "tabs", "aria-label": "Camera" }, tabLinks),
    ...Object.values(panels));
  view.replaceChildren(node);

  // The picture area shows the newest snapshot or says why there is none. A snapshot that fails or does not
  // come takes the last one away, so an old picture never looks live.
  const SNAPSHOT_LATE_MS = 12000; // the Bridge itself gives up after 10 s
  let loading = null; // the snapshot on its way; any other one that still arrives is ignored
  let wasGone = false;
  let stale = false;  // the Overview was not shown, so the picture there is old

  function noPicture(text, more) {
    loading = null;
    previewBox.replaceChildren(h("div", { class: "nopicture" }, h("strong", { text }), more ? h("span", { text: more }) : null));
  }

  function refreshImage() {
    if (tab !== "overview" || !detail?.channels?.length || sourceGone(detail) || loading) return;
    const next = h("img", { alt: "Snapshot from the camera's selected stream" });
    const failed = () => { if (loading === next) noPicture("No snapshot available for this stream", "The Bridge keeps trying."); };
    loading = next;
    next.addEventListener("load", () => { if (loading === next) { loading = null; previewBox.replaceChildren(next); } });
    next.addEventListener("error", failed);
    setTimeout(failed, SNAPSHOT_LATE_MS);
    next.src = `/api/cameras/${encodeURIComponent(filename)}/frame?channel=${channel}&t=${Date.now()}`;
  }

  function newPicture() {
    noPicture("Loading snapshot…");
    refreshImage();
  }

  function drawSource(d) {
    const gone = sourceGone(d);
    const since = gone ? goneSince(d) : "";
    const help = gone ? GONE_HELP : "";
    if (goneNote.textContent !== help) goneNote.textContent = help; // a screen reader says it once
    previewNote.hidden = gone;
    if (gone) noPicture(`${NOT_ANSWERING} ${since}`.trim(), GONE_HELP);
    else if (wasGone) newPicture();
    wasGone = gone;
  }

  function drawSeg() {
    seg.replaceChildren(...(detail.channels || []).map((c) => h("button", {
      type: "button", "aria-pressed": String(c.channel === channel),
      onclick: (ev) => {
        channel = c.channel;
        for (const b of seg.children) b.setAttribute("aria-pressed", String(b === ev.currentTarget));
        if (!sourceGone(detail)) newPicture();
      },
    }, c.label)));
  }

  let drawnActions = null;
  function drawActions(d, label) {
    const removeBtn = h("button", {
      type: "button", class: "btn danger",
      onclick: async () => {
        if (!confirm(`Remove ${label} from the Bridge? It stops, and its settings file is kept in camera_data/removed/. Delete it in Protect yourself if you no longer want it there.`)) return;
        try {
          await api(`/api/cameras/${encodeURIComponent(filename)}`, { method: "DELETE" });
          toast(`${label} removed`);
          location.hash = "#/cameras";
        } catch (err) { toast(err.message, "error"); }
      },
    }, "Remove");
    removeBtn.disabled = !!working;
    actions.replaceChildren(
      h("button", { type: "button", class: `btn ${d.running ? "" : "primary"}`, disabled: !!working, onclick: () => act(d.running ? "stop" : "start") },
        working && working !== "restart" ? "Working…" : d.running ? "Stop" : "Start"),
      d.running ? h("button", { type: "button", class: "btn", title: "Reconnect to Protect and re-sync all settings", disabled: !!working, onclick: () => act("restart") },
        working === "restart" ? "Working…" : "Restart") : null,
      removeBtn);
  }
  function drawButtons() {
    const label = labelOf();
    const buttons = `${detail.running} ${label} ${working}`;
    if (buttons !== drawnActions) { drawnActions = buttons; drawActions(detail, label); } // a poll never takes the focus
  }
  // Start, Stop and Restart (only here, not on the cameras list): the buttons wait, disabled, until the Bridge answered.
  let working = null;
  async function act(action) {
    working = action; drawButtons();
    await startStop(detail, action);
    working = null;
    await load();
    if (view.contains(node)) drawButtons();
  }

  function setTitle() {
    const name = CAMERA_TABS.find(([id]) => id === tab)[1];
    document.title = `${labelOf()}${tab === "overview" ? "" : ` · ${name}`} · UniFi Bridge`;
  }

  // The header and the Protect connection card. `for` comes from the health answer, when the Bridge gives it.
  function drawHeader() {
    const d = detail;
    const label = labelOf();
    const st = camState(d, d.adoption_slot ? d.settings : null);
    const p = health?.protect || {};
    const gone = sourceGone(d);
    const since = gone ? goneSince(d) : st.cls === "ok" && p.connectedFor != null ? `for ${fmtAge(p.connectedFor)}` : "";
    for (const el of [title, crumbName, settingsName]) if (el.textContent !== label) el.textContent = label;
    setTitle();
    put(statusPill, st, () => statusPill.replaceChildren(pill(st)));
    if (sinceText.textContent !== since) sinceText.textContent = since;
    const what = [cameraKind(info?.sourceKind, d.host), d.model ? `shown in Protect as ${d.model}` : null].filter(Boolean).join(", ");
    if (sub.textContent !== what) sub.textContent = what;

    const kv = [
      ["State", `${st.text}${since ? ` ${since}` : ""}`],
      ["Adopted", d.adopted ? "Yes" : "No"],
      p.lastMessageAgo != null && d.running ? ["Last message", `${fmtAge(p.lastMessageAgo)} ago`, "num"] : null,
      p.connects != null && d.running ? ["Connections", `${p.connects} since the Bridge started`] : null,
      ["Shown as", d.model || "–"],
      ["MAC", d.mac || "–", "mono"],
      ["Firmware", d.firmware || "–", "mono small"],
      ["Settings file", d.settings || filename, "mono small"],
    ].filter(Boolean);
    put(connList, kv, () => connList.replaceChildren(...kv.flatMap(([k, v, cls]) => [h("dt", { text: k }), h("dd", { class: cls || null, text: v })])));
    const note = st.text === "Waiting for adoption" ? "Open Protect, find the camera under UniFi Devices and press Adopt." : "";
    if (connNote.textContent !== note) connNote.textContent = note;
    connNote.hidden = !note;
    const err = !d.running && d.last_error ? d.last_error : "";
    if (connErr.textContent !== err) connErr.textContent = err;

    drawButtons();
  }

  function drawStreams() {
    const d = detail;
    const now = Object.fromEntries((health?.channels || []).map((c) => [c.label, c]));
    const rows = (d.channels || []).map((c) => [c.label, c.source || "–", fmtSize(c), c.fps ?? "–", fmtRate(c.bitrate), c.codec || "–",
      now[c.label] ? [now[c.label].level, now[c.label].text, now[c.label].reasons || []] : null]);
    put(channelsBody, rows, () => channelsBody.replaceChildren(...(rows.length ? rows.map(([label, source, size, fps, rate, codec, state]) => h("tr", {},
      h("th", { scope: "row", text: label }),
      h("td", { class: "mono small", text: source }),
      h("td", { class: "mono small", text: size }),
      h("td", { class: "mono small", text: String(fps) }),
      h("td", { class: "mono small", text: rate }),
      h("td", { class: "mono small", text: codec }),
      h("td", {}, state
        ? [h("span", { class: "chanstate" }, h("span", { class: `dot ${state[0]}`, "aria-hidden": "true" }), state[1][0].toUpperCase() + state[1].slice(1)),
          ...state[2].map((r) => h("span", { class: `sub ${state[0] === "bad" ? "badtext" : "warntext"}`, text: r }))]
        : h("span", { class: "muted", text: "–" }))))
      : [h("tr", {}, h("td", { colspan: "7", class: "muted", text: "This camera has no streams in its settings file." }))])));
    const det = d.frigate?.enabled && d.frigate.detectStream ? `Frigate detects on the ${d.frigate.detectStream} stream.` : "";
    const text = [det, health ? "" : "What each stream is doing now comes from the Bridge's health check, which did not answer."].filter(Boolean).join(" ");
    if (streamsNote.textContent !== text) streamsNote.textContent = text;
    streamsNote.hidden = !text;
  }

  function drawOverview() {
    const d = detail;
    ptzBox.replaceChildren(d.ptz?.enabled
      ? h("div", {}, h("dl", { class: "kv" },
          h("dt", { text: "Control" }), h("dd", { text: (d.ptz.backend || "").toUpperCase() }),
          h("dt", { text: "Camera" }), h("dd", { class: "mono", text: d.ptz.host || "–" }),
          h("dt", { text: "Profile" }), h("dd", { class: "mono", text: d.ptz.profile || "–" })),
        h("p", { class: "muted small", style: "margin:10px 0 0", text: "Move the camera and manage presets from Protect's live view." }))
      : h("p", { class: "muted", text: "This camera has no PTZ." }));

    audioList.replaceChildren(
      h("li", {}, h("span", { text: "Microphone" }), h("span", { class: d.audio?.mic ? "oktext" : "muted", text: d.audio?.mic ? "Camera audio (AAC + Opus)" : "Silent track" })),
      h("li", {}, h("span", { text: "Talk-back" }), talkbackText(d.audio)));

    drawSource(d);
    if (!seg.childElementCount && d.channels?.length) { drawSeg(); refreshImage(); }
    drawSim(d);
  }

  function draw() {
    drawHeader();
    drawOverview();
    drawStreams();
  }

  let simDrawnFor = null;
  function drawSim(d) {
    const ready = d.running && d.connected;
    if (simDrawnFor === ready) return;
    simDrawnFor = ready;
    if (!ready) { simBox.replaceChildren(h("p", { class: "muted", text: "Start the camera and let it connect to Protect to send test events." })); return; }
    const q = `?camera=${encodeURIComponent(filename)}`;
    const send = async (kind, payload, okMsg) => {
      try { await api(`/api/sim/${kind}${q}`, { method: "POST", body: JSON.stringify(payload) }); toast(okMsg); }
      catch (err) { toast(err.message, "error"); }
    };
    const secs = h("input", { type: "number", min: "1", max: "300", value: "10", style: "width:90px" });
    const objSel = h("select", { "aria-label": "Smart detection type" }, ["person", "vehicle", "animal"].map((o) => h("option", { value: o, text: o[0].toUpperCase() + o.slice(1) })));
    const audioTypes = { alrmSpeak: "Speech", alrmBark: "Bark", alrmBabyCry: "Baby cry", alrmSmoke: "Smoke alarm", alrmCmonx: "CO alarm", alrmSiren: "Siren", alrmBurglar: "Burglar alarm", alrmCarHorn: "Car horn", alrmGlassBreak: "Glass break" };
    const audioSel = h("select", { "aria-label": "Audio detection type" }, Object.entries(audioTypes).map(([v, t]) => h("option", { value: v, text: t })));
    const row = (label, ...kids) => h("div", { class: "simrow" }, h("span", { text: label }), ...kids);
    const sec = () => Math.max(1, Math.min(300, Number(secs.value) || 10));
    simBox.replaceChildren(
      h("label", { class: "simrow" }, h("span", { text: "Duration (seconds)" }), secs),
      row("Motion", h("button", { type: "button", class: "btn sm", "aria-label": "Send motion", onclick: () => send("motion", { state: "pulse", seconds: sec() }, `Motion for ${sec()} s`) }, "Send")),
      row("Smart detection", objSel, h("button", { type: "button", class: "btn sm", "aria-label": "Send smart detection", onclick: () => send("smart", { objectType: objSel.value, seconds: sec() }, `${objSel.value} crossing for ${sec()} s`) }, "Send")),
      row("Audio detection", audioSel, h("button", { type: "button", class: "btn sm", "aria-label": "Send audio detection", onclick: () => send("audio", { type: audioSel.value, seconds: sec() }, `${audioTypes[audioSel.value]} for ${sec()} s`) }, "Send")),
      row("Day / night", h("button", { type: "button", class: "btn sm", onclick: () => send("daynight", { scene: "DAY" }, "Scene: day") }, "Day"),
        h("button", { type: "button", class: "btn sm", onclick: () => send("daynight", { scene: "NIGHT" }, "Scene: night") }, "Night")),
      h("p", { class: "muted small", text: "Events go to Protect as if the camera saw them." }));
  }

  // Frigate detections: on/off per camera; what to detect, zones and sensitivity come from Protect. Drawn only when
  // it changed, so a poll never takes the focus from the button.
  function drawAi(fs) {
    const on = !!detail?.frigate?.enabled;
    const cam = fs?.cameras?.[filename];
    const lines = [];
    if (!fs?.available) lines.push("Frigate is not part of this Bridge image.");
    else if (on && !cam) lines.push("Waiting for the Frigate config to be written (a few seconds)…");
    else if (on && cam) {
      const d = cam.detection || {};
      const objs = (d.objects || []).map((o) => `${o.type} ${o.confidence}%`).join(", ");
      lines.push(`Detecting on ${cam.detectStream} (${(cam.detectSize || []).join("×")}) · Frigate ${fs.websocket ? "connected" : "not connected"}`);
      lines.push(d.active ? `Now: ${objs || "tracking"}` : "Now: nothing detected");
      lines.push(`${d.sent || 0} detection messages sent to Protect since the Bridge started`);
    }
    put(aiBox, [on, lines], () => {
      const toggle = h("button", { type: "button", class: on ? "btn sm" : "btn sm primary", onclick: async () => {
        toggle.disabled = true;
        try {
          await api(`/api/cameras/${encodeURIComponent(filename)}/frigate`, { method: "POST", body: JSON.stringify({ enabled: !on }) });
          toast(on ? "Detections off; the camera reconnects to Protect" : "Detections on; the camera reconnects to Protect");
          load();
        } catch (err) { toast(`Could not change detections: ${err.message}`, "error"); toggle.disabled = false; }
      } }, on ? "Turn off" : "Turn on");
      aiBox.replaceChildren(
        h("div", { class: "headrow" }, h("span", { text: on ? "On" : "Off", class: on ? "oktext" : "muted" }), toggle),
        ...lines.map((t) => h("p", { class: "muted small", text: t })),
        h("p", { class: "muted small", text: "What to detect, zones and sensitivity are set in Protect (camera > Smart detections)." }));
    });
  }
  // Video player (docs/simulation.md "Video player"): play an uploaded clip through this camera's
  // streams, so Protect records it and Frigate detects what is in it.
  let playerSig = null;
  const fmtSecs = (s) => (s == null ? "?" : fmtWait(Math.round(s)));
  const fmtBytes = (b) => (b >= 1e6 ? `${(b / 1e6).toFixed(1)} MB` : `${Math.round(b / 1000)} kB`);

  function playerText(p) {
    if (!p.enabled) return "Off: the camera shows its own source.";
    const st = p.status || {};
    const chans = Object.values(st.channels || {});
    const running = chans.filter((c) => c.running).length;
    const feeds = running ? `${running} of ${chans.length} channel feeds running` : "Feeds start when the camera's streams are read (camera connected to Protect)";
    if (st.requested) {
      const pos = `${fmtSecs(st.position)}${st.duration ? ` of ${fmtSecs(st.duration)}` : ""}`;
      return `Playing ${st.requested}${st.loop ? " (looping)" : ""} · ${pos} · ${feeds}`;
    }
    return `Idle: ${p.idleClip ? `looping ${p.idleClip}` : "test pattern"}${st.finished ? ` (last: ${st.finished})` : ""} · ${feeds}`;
  }

  function drawPlayer(p, lib) {
    const cam = encodeURIComponent(filename);
    const clips = lib.clips || [];
    const toggle = h("button", { type: "button", class: p.enabled ? "btn sm" : "btn sm primary", onclick: async () => {
      if (!confirm(p.enabled ? "Turn the video player off? The camera goes back to its own source and reconnects to Protect."
        : "Turn the video player on? The camera's channels switch to player streams (idle: test pattern). go2rtc restarts, so every camera's video pauses for a few seconds, and this camera reconnects to Protect.")) return;
      toggle.disabled = true;
      try {
        await api("/api/sim/player", { method: "POST", body: JSON.stringify({ camera: filename, enabled: !p.enabled }) });
        toast(p.enabled ? "Video player off" : "Video player on");
      } catch (err) { toast(err.message, "error"); }
      playerSig = null; loadPlayer(); load();
    } }, p.enabled ? "Turn off" : "Turn on");

    const kids = [h("div", { class: "headrow" }, h("span", { text: p.enabled ? "On" : "Off", class: p.enabled ? "oktext" : "muted" }), toggle), playerStatus];
    if (p.enabled) {
      const clipSel = h("select", { "aria-label": "Clip" }, clips.length ? clips.map((c) => h("option", { value: c.name, text: c.name })) : h("option", { value: "", text: "No clips yet" }));
      const chanSel = h("select", { "aria-label": "Channels" }, h("option", { value: "all", text: "All channels" }),
        (p.channels || []).map((c) => h("option", { value: String(c.channel), text: `${["High", "Medium", "Low"][c.channel]} only (${c.width}×${c.height})` })));
      const loopBox = h("input", { type: "checkbox", id: "player-loop" });
      const play = h("button", { type: "button", class: "btn sm primary", disabled: !clips.length, onclick: async () => {
        const body = { camera: filename, clip: clipSel.value, loop: loopBox.checked, channel: chanSel.value === "all" ? "all" : Number(chanSel.value) };
        try { await api("/api/sim/play", { method: "POST", body: JSON.stringify(body) }); toast(`Playing ${clipSel.value}`); loadPlayer(); }
        catch (err) { toast(err.message, "error"); }
      } }, "Play");
      const stop = h("button", { type: "button", class: "btn sm", "aria-label": "Stop the clip", onclick: async () => {
        try { await api("/api/sim/play/stop", { method: "POST", body: JSON.stringify({ camera: filename }) }); toast("Stopped: back to idle"); loadPlayer(); }
        catch (err) { toast(err.message, "error"); }
      } }, "Stop");
      kids.push(
        h("div", { class: "btnrow" }, clipSel, chanSel,
          h("label", { for: "player-loop", style: "display:flex;align-items:center;gap:6px" }, loopBox, "Loop"), play, stop),
        h("p", { class: "muted small", text: p.audio ? "Clip audio goes to Protect (AAC + Opus); silence while idle." : "Video only: Protect gets a silent audio track." }));
    }

    // The native picker is hidden; a default button opens it and the chosen name shows next to it (DESIGN.md §4).
    const fileName = h("span", { class: "muted small mono", "aria-live": "polite", text: "No clip chosen" });
    const file = h("input", { type: "file", hidden: true, accept: (lib.extensions || []).join(","), "aria-label": "Clip file",
      onchange: () => { fileName.textContent = file.files?.[0]?.name || "No clip chosen"; } });
    const choose = h("button", { type: "button", class: "btn sm", onclick: () => file.click() }, "Choose clip…");
    const upload = h("button", { type: "button", class: "btn sm", onclick: async () => {
      const f = file.files && file.files[0];
      if (!f) { toast("Choose a video file first", "error"); return; }
      if (lib.maxBytes && f.size > lib.maxBytes) { toast(`File is larger than ${fmtBytes(lib.maxBytes)}`, "error"); return; }
      upload.disabled = true; upload.textContent = "Uploading…";
      try {
        const res = await fetch(`/api/sim/clips/${encodeURIComponent(f.name)}`, { method: "PUT", headers: { "Content-Type": "application/octet-stream" }, body: f });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || res.statusText);
        toast(`Uploaded ${data.name}`);
      } catch (err) { toast(`Upload failed: ${err.message}`, "error"); }
      playerSig = null; loadPlayer();
    } }, "Upload");
    kids.push(
      h("h3", { style: "margin-top:6px", text: "Clips" }),
      clips.length ? h("ul", { class: "list" }, clips.map((c) => h("li", {},
        h("span", { class: "mono small", text: c.name }),
        h("span", { style: "display:flex;gap:10px;align-items:center" },
          h("span", { class: "muted small num", text: [fmtSecs(c.duration), fmtBytes(c.size), c.hasAudio ? "audio" : "no audio"].join(" · ") }),
          h("button", { type: "button", class: "btn sm danger", "aria-label": `Delete ${c.name}`, onclick: async () => {
            if (!confirm(`Delete ${c.name}?`)) return;
            try { await api(`/api/sim/clips/${encodeURIComponent(c.name)}`, { method: "DELETE" }); toast(`Deleted ${c.name}`); }
            catch (err) { toast(err.message, "error"); }
            playerSig = null; loadPlayer();
          } }, "Delete")))))
        : h("p", { class: "muted small", text: "No clips yet. Clips are shared by all cameras." }),
      h("div", { class: "btnrow filepick" }, file, choose, fileName, upload),
      h("p", { class: "muted small", text: `Up to ${fmtBytes(lib.maxBytes || 0)}; ${(lib.extensions || []).join(" ")}. Each channel encodes a clip once (to its own size and bitrate) and keeps it for replays.` }));
    playerBox.replaceChildren(...kids);
  }

  async function loadPlayer() {
    let p, lib;
    try {
      [p, lib] = await Promise.all([api(`/api/sim/player?camera=${encodeURIComponent(filename)}`), api("/api/sim/clips")]);
    } catch (err) {
      playerBox.replaceChildren(h("p", { class: "err", text: `Video player: ${err.message}` }));
      playerSig = null;
      return;
    }
    const sig = JSON.stringify([p.enabled, p.audio, p.idleClip, p.channels, (lib.clips || []).map((c) => [c.name, c.size, c.modified])]);
    if (sig !== playerSig) { playerSig = sig; drawPlayer(p, lib); }
    playerStatus.textContent = playerText(p);
  }

  async function load() {
    const before = bellWrites;
    const first = !detail;
    try {
      detail = await api(`/api/cameras/${encodeURIComponent(filename)}/detail`);
    } catch (err) {
      if (!view.contains(node)) return;
      view.replaceChildren(h("p", { class: "err", text: `Could not load ${filename}: ${err.message}` }), h("a", { href: "#/cameras", text: "Back to cameras" }));
      timers.forEach(clearInterval); timers = [];
      return;
    }
    if (!view.contains(node)) return; // another page opened meanwhile
    if (before === bellWrites && detail.doorbell) bellOn = !!detail.doorbell.enabled;
    draw();
    loadModules().catch(() => { /* keep the last known state */ }).then(() => drawDoorbell());
    if (tab === "overview") api("/api/frigate/status").then(drawAi).catch(() => drawAi(null));
    if (first && tab === "logs") logs.load();
  }

  // Every 5 s on Overview and Streams; on the other tabs every 30 s, for the header's "for 5 min".
  let healthAt = 0;
  async function loadHealth() {
    if (tab !== "overview" && tab !== "streams" && Date.now() - healthAt < 30000) return;
    healthAt = Date.now();
    try {
      const res = await api("/api/bridge/health");
      health = (res.cameras || []).find((c) => c.settings === filename) || null;
    } catch { health = null; }
    if (detail && view.contains(node)) { drawHeader(); drawStreams(); }
  }

  async function loadInfo() {
    try {
      const res = await api("/api/bridge/cameras");
      info = (res.cameras || []).find((c) => c.settings === filename) || null;
    } catch { /* an older Bridge: the header goes without what the camera is */ }
    if (detail && view.contains(node)) drawHeader();
  }

  // Show one tab. Called again by the router when only the tab in the address changed.
  function show(next) {
    if (tab !== "overview" && next === "overview") stale = true;
    tab = next;
    for (const a of tabLinks) a.setAttribute("aria-current", a.dataset.tab === tab ? "page" : "false");
    for (const [id, panel] of Object.entries(panels)) panel.hidden = id !== tab;
    setTitle();
    if (!detail) return;
    if (tab === "overview") {
      if (stale && !sourceGone(detail) && detail.channels?.length) newPicture();
      stale = false;
      loadPlayer();
      api("/api/frigate/status").then(drawAi).catch(() => drawAi(null));
    }
    loadHealth();
    if (tab === "logs") logs.load();
  }

  cameraPage = { filename, node, show };
  show(tab);
  every(load);
  every(() => { if (tab === "overview") loadPlayer(); });
  timers.push(setInterval(refreshImage, 5000));
  every(loadHealth, STATUS_POLL_MS);
  every(loadInfo, 30000);
  logs.start();
}

// The Audio card's talk-back line, from the detail's audio.talkback (Web/bridge_api.py talkback_state, docs/talkback.md).
const TALKBACK_TEXT = {
  available: "Available: Protect's talk button plays on the camera's speaker",
  none: "Not available: the camera's source has no talk-back track",
  off: "Off in this camera's settings (talkback.enabled)",
  unknown: "Not known yet: the Bridge checks when the camera connects to Protect",
};
function talkbackText(audio) {
  const state = audio?.talkback || (audio?.speaker ? "available" : "unknown");
  const on = state === "available";
  return h("span", { class: on ? "oktext" : "muted", text: TALKBACK_TEXT[state] || TALKBACK_TEXT.unknown });
}

// ---------- add camera wizard (#/add) ----------
// Onboarding (roadmap Phase 3) in five steps: find the camera (and read it) -> streams -> name and model -> review and
// create -> adopt in Protect. Backend: Web/onboarding_api.py. Camera passwords stay in this page's memory and go to
// the Bridge only.
const prettyModel = (m) => m.replace(/^UVC_/, "").split("_").map((t) => (/^(G\d|AI|PTZ|LPR|POE|DSLR|AFI|VC|UVC)$/.test(t) ? t : t[0] + t.slice(1).toLowerCase())).join(" ");
const SIM_STREAMS = ["SIM_TestPattern", "SIM_TestPattern_720", "SIM_TestPattern_360"];
const CHANNELS = ["High", "Medium", "Low"];
const STEP_NAMES = ["Find the camera", "Streams", "Name and model", "Review", "Adopt in Protect"];
const cleanName = (s) => s.trim().replace(/[^A-Za-z0-9_-]+/g, "_").replace(/^_+|_+$/g, "");

function renderAdd() {
  const state = {
    step: 1, sim: false, address: "", device: null, urls: [], user: "", pass: "", tapoPass: "",
    probe: null, picks: ["", "", ""], derive: true, name: "", model: "", ptz: false, frigate: true, file: "", result: null,
  };
  const stepsEl = h("ol", { class: "steps", "aria-label": "Steps" });
  const body = h("div", { class: "stack wizbody" });
  view.replaceChildren(
    h("div", { class: "crumbs" }, h("a", { href: "#/cameras" }, "Cameras"), h("span", { "aria-hidden": "true", text: "/" }), h("span", { text: "Add camera" })),
    h("h1", { text: "Add a camera" }),
    stepsEl, body);

  function drawSteps() {
    stepsEl.replaceChildren(...STEP_NAMES.map((t, i) => h("li", {
      "aria-current": state.step === i + 1 ? "step" : null, class: state.step > i + 1 ? "done" : null,
    }, h("span", { class: "stepnum", "aria-hidden": "true", text: String(i + 1) }),
    h("span", { class: "steptext" }, h("span", { class: "sr", text: `Step ${i + 1}${state.step > i + 1 ? ", done" : ""}: ` }), t))));
  }
  // A new step takes the focus to its heading, so the keyboard and a screen reader start at its top.
  function go(step, focus = true) {
    state.step = step; drawSteps();
    [null, step1, step2, step3, step4, step5][step]();
    if (focus) body.querySelector("h2")?.focus();
  }
  const heading = (text) => h("h2", { tabindex: "-1", text });

  const fmtProfile = (p) => [p.width && p.height ? `${p.width}×${p.height}` : "size measured later", p.encoding, p.fps ? `${p.fps} fps` : null].filter(Boolean).join(" · ");
  const sizeOf = (p) => (p && p.width && p.height ? `${p.width}×${p.height}` : null);

  // What the probe found, as the steps after it use it.
  function found() {
    const r = state.probe || { profiles: [], plan: { existing: [], derive: [] } };
    const plan = r.plan || {};
    const profiles = (r.profiles || []).filter((p) => p.uri && !p.error && (!p.encoding || /^(H264|H265|HEVC)$/.test(p.encoding)));
    const byToken = Object.fromEntries((r.profiles || []).map((p) => [p.token, p]));
    const existing = state.sim ? SIM_STREAMS.map((name) => ({ name, profile: null })) : (plan.existing || []);
    const optionLabel = (value) => {
      if (!value) return "None";
      const [kind, key] = [value.slice(0, 2), value.slice(2)];
      if (kind === "e:") {
        const ex = existing.find((e) => e.name === key);
        const size = sizeOf(byToken[ex?.profile]);
        return `Reuse go2rtc stream ${key}${size ? ` (${size})` : ""}`;
      }
      const p = byToken[key];
      return `New stream: ${p?.name || key} (${p ? fmtProfile(p) : "?"})`;
    };
    const derivePlan = () => {
      const used = state.picks.filter(Boolean).length;
      return state.sim || !state.derive ? [] : (plan.derive || []).slice(0, Math.max(0, 3 - used));
    };
    const tapo = r.kind === "onvif" && !!r.device?.tapo;
    return { r, plan, profiles, byToken, existing, optionLabel, derivePlan, tapo };
  }

  // Step 1: ONVIF discovery or an address (then the probe), stream URLs, or a simulated camera
  function step1() {
    const foundBox = h("div", {}, h("p", { class: "muted pad", text: "Searching the network…" }));
    const hostIn = h("input", { type: "text", placeholder: "192.0.2.41 or 192.0.2.41:2020", autocomplete: "off", value: state.address });
    const userIn = h("input", { type: "text", autocomplete: "off", value: state.user });
    const passIn = h("input", { type: "password", autocomplete: "off", value: state.pass });
    const urlsIn = h("textarea", { rows: "3", placeholder: "rtsp://user:pass@192.0.2.41:554/stream1\nrtsp://user:pass@192.0.2.41:554/stream2", autocomplete: "off" },
      state.urls.join("\n"));
    const progress = h("p", { class: "progress", role: "status" });
    const checkBtn = h("button", { type: "button", class: "btn primary" }, "Check the camera");

    function drawFound(devices) {
      if (!devices.length) {
        foundBox.replaceChildren(h("p", { class: "muted pad", text: "No ONVIF cameras answered. Enter the camera's address or its stream addresses below." }));
        return;
      }
      foundBox.replaceChildren(h("div", { class: "tablewrap" }, h("table", { class: "camtable wiz" },
        h("thead", {}, h("tr", {}, h("th", { scope: "col", style: "width:44%", text: "Camera" }), h("th", { scope: "col", style: "width:24%", text: "Address" }),
          h("th", { scope: "col" }, h("span", { class: "sr", text: "Choose" })))),
        h("tbody", {}, devices.map((d) => {
          const name = d.name || "ONVIF camera";
          const chosen = state.device?.address === d.address;
          return h("tr", {},
            h("th", { scope: "row" }, name, h("span", { class: "sub", text: d.hardware && d.hardware !== d.name ? d.hardware : "ONVIF" })),
            h("td", { class: "mono", text: d.address }),
            h("td", { class: "actionscell" }, h("div", { class: "rowactions" },
              d.inUse?.length ? h("span", { class: "pill off", title: "Already used by the Bridge", text: `Already added as ${d.inUse.join(", ")}` }) : null,
              h("button", { type: "button", class: `btn sm ${chosen ? "" : "primary"}`, "aria-pressed": chosen ? "true" : "false",
                "aria-label": `Use ${name} at ${d.address}`, onclick: () => {
                  state.device = d; hostIn.value = d.address; urlsIn.value = "";
                  drawFound(devices);
                  userIn.focus();
                } }, chosen ? "Chosen" : "Use this camera"))));
        })))));
    }
    async function scan() {
      foundBox.replaceChildren(h("p", { class: "muted pad", text: "Searching the network…" }));
      try {
        const res = await api("/api/onboarding/discover");
        drawFound(res.devices || []);
      } catch (err) {
        foundBox.replaceChildren(h("p", { class: "err pad", text: `Discovery failed: ${err.message}. Enter an address below.` }));
      }
    }
    // The probe: ONVIF with the user's account, or ffprobe of the URLs. Read-only on the camera.
    async function check() {
      const address = hostIn.value.trim();
      const urls = urlsIn.value.split(/\s+/).map((u) => u.trim()).filter(Boolean).slice(0, 3);
      if (!address && !urls.length) { toast("Pick a camera or enter an address", "error"); return; }
      if (state.device && state.device.address !== address) state.device = null;
      state.address = urls.length ? "" : address; state.urls = urls; state.sim = false; state.probe = null;
      state.user = urls.length ? "" : userIn.value.trim(); state.pass = urls.length ? "" : passIn.value;
      checkBtn.disabled = true;
      progress.textContent = urls.length ? "Reading the streams (ffprobe)…" : "Asking the camera what it can do…";
      try {
        // A discovered camera is probed at the device-service URL it announced (path and port included).
        const target = state.device?.xaddr && state.device.address === state.address ? state.device.xaddr : state.address;
        const payload = urls.length ? { urls } : { address: target, username: state.user, password: state.pass };
        state.probe = await api("/api/onboarding/probe", { method: "POST", body: JSON.stringify(payload) });
        const plan = state.probe.plan || {};
        state.picks = [0, 1, 2].map((i) => plan.channels?.[i] || "");
        state.derive = (plan.derive || []).length > 0;
        state.model = plan.model || "UVC_G4_DOME";
        state.ptz = !!plan.ptz; state.frigate = !!plan.frigate;
        const dev = state.probe.device || {};
        state.name = state.name || cleanName(state.device?.name || dev.model || "Camera");
        go(2);
      } catch (err) {
        state.probe = null;
        progress.replaceChildren(h("span", { class: "err", text: `Could not read the camera: ${err.message}` }));
        checkBtn.disabled = false;
      }
    }
    checkBtn.addEventListener("click", check);

    body.replaceChildren(h("div", { class: "wizcols" },
      h("div", { class: "stack" },
        h("section", { class: "panel", "aria-labelledby": "found-h" },
          h("div", { class: "cardhead" }, h("h2", { id: "found-h", tabindex: "-1", text: "Found on your network" }),
            h("button", { type: "button", class: "btn sm", onclick: scan }, "Search again")),
          foundBox),
        h("section", { class: "panel", "aria-labelledby": "man-h" },
          h("h2", { id: "man-h", text: "Or enter it yourself" }),
          h("div", { class: "fields3" },
            h("label", { class: "field" }, "Camera address (ONVIF)", hostIn),
            h("label", { class: "field" }, "User name (the camera's ONVIF account)", userIn),
            h("label", { class: "field" }, "Password", passIn)),
          h("label", { class: "field" }, "Stream addresses, for cameras without ONVIF (RTSP or tapo://, one per line, up to 3)", urlsIn),
          h("div", { class: "btnrow", style: "align-items:center" }, checkBtn,
            h("span", { class: "muted small", text: "The Bridge reads the camera's streams. It changes nothing on the camera." })),
          progress),
        h("section", { class: "panel simcam", "aria-labelledby": "sim-h" },
          h("div", {}, h("h2", { id: "sim-h", text: "Simulated camera" }),
            h("p", { class: "muted", text: "A test pattern (1080p, 720p, 360p) instead of a real camera. Use it to try Protect features." })),
          h("button", { type: "button", class: "btn", onclick: () => {
            state.sim = true; state.probe = null; state.picks = SIM_STREAMS.map((s) => `e:${s}`); state.derive = false;
            state.ptz = false; state.frigate = false; state.model = "UVC_G4_DOME"; state.name = "";
            go(3);
          } }, "Add a simulated camera"))),
      h("aside", { class: "note nextcard", "aria-labelledby": "next-h" },
        h("h2", { id: "next-h", class: "strong", style: "font-size:.95rem;margin-bottom:8px", text: "What happens next" }),
        h("ol", {},
          h("li", { text: "The Bridge reads the camera's streams, sound and pan-and-tilt." }),
          h("li", { text: "You choose which stream goes to High, Medium and Low." }),
          h("li", { text: "You give it a name. The Bridge picks the UniFi model that fits." }),
          h("li", { text: "The camera appears in Protect, waiting for adoption." }),
          h("li", { text: "Press Adopt in Protect. Detection starts by itself." })))));
    scan();
  }

  // Step 2: what the camera has, and which stream goes to High, Medium and Low
  function step2() {
    const { r, plan, profiles, existing, optionLabel, tapo } = found();
    const dev = r.device || {};
    const ptz = r.ptz || {};
    const ai = r.audioIn || {};
    const ao = r.audioOut || {};
    const ev = r.events || {};
    const img = r.imaging || {};
    const node = ptz.node || {};
    const imgVals = Object.entries(img.settings || {}).map(([k, v]) => `${k} ${v}`).join(", ");
    const row = (label, value, ok) => [h("dt", { text: label }), h("dd", { class: ok === true ? "oktext" : ok === false ? "muted" : null, text: value })];
    const deriveBox = h("div");
    const tapoIn = h("input", { type: "password", autocomplete: "off", placeholder: "Leave empty to read the camera's RTSP streams", value: state.tapoPass,
      oninput: (e) => { state.tapoPass = e.target.value; } });
    const choices = [...existing.map((e) => `e:${e.name}`), ...profiles.map((p) => `p:${p.token}`)];
    const selects = CHANNELS.map((label, i) => h("select", { "aria-label": `${label} stream`, onchange: (e) => { state.picks[i] = e.target.value; drawDerive(); } },
      [h("option", { value: "", text: i ? "None" : "Choose…" }), ...choices.map((v) => h("option", { value: v, selected: v === state.picks[i], text: optionLabel(v) }))]));

    function drawDerive() {
      const sizes = plan.derive || [];
      const used = state.picks.filter(Boolean).length;
      if (!sizes.length || used >= 3) { deriveBox.replaceChildren(); return; }
      const box = h("input", { type: "checkbox", checked: state.derive, onchange: (e) => { state.derive = e.target.checked; } });
      deriveBox.replaceChildren(h("label", { class: "check" }, box,
        h("span", {}, `Make the missing ${CHANNELS.slice(used).join(" and ")} by re-encoding the smallest stream to ${sizes.slice(0, 3 - used).map((s) => `${s.width}×${s.height}`).join(" and ")}`,
          h("span", { class: "muted small", style: "display:block", text: "ffmpeg inside go2rtc (CPU while Protect or Frigate watches); no extra camera session. Protect needs three different sizes for Auto quality." }))));
    }
    drawDerive();

    body.replaceChildren(
      h("section", { class: "panel", "aria-labelledby": "st-h" },
        h("div", {}, h("h2", { id: "st-h", tabindex: "-1", text: r.kind === "urls" ? "The streams" : `What ${dev.model || state.device?.name || state.address || "the camera"} has` }),
          h("p", { class: "muted small", style: "margin-top:4px", text: "Read-only: the Bridge asked for information and changed nothing on the camera." })),
        r.inUse?.length ? h("div", { class: "note small" }, h("strong", { text: "Already in the Bridge: " }), r.inUse.join(", "),
          ". Reusing its go2rtc streams (below) opens no extra session on the camera.") : null,
        h("div", { class: "tablewrap" }, h("table", { class: "probe" },
          h("thead", {}, h("tr", {}, ["Stream", "Codec", "Size", "FPS", "Bitrate", "Keyframe", "Audio"].map((t) => h("th", { scope: "col", text: t })))),
          h("tbody", {}, (r.profiles || []).map((p) => h("tr", {},
            h("td", {}, h("span", { style: "font-weight:600", text: p.name || p.token }), p.uri ? h("div", { class: "mono small muted", text: p.uri }) : null,
              p.error ? h("div", { class: "err", text: p.error }) : null, p.note ? h("div", { class: "muted small", text: p.note }) : null),
            h("td", { class: "mono small", text: p.encoding || "–" }),
            h("td", { class: "mono small", text: sizeOf(p) || "–" }),
            h("td", { class: "mono small", text: p.fps ?? "–" }),
            h("td", { class: "mono small", text: p.bitrateKbps ? `${p.bitrateKbps} kb/s` : "–" }),
            h("td", { class: "mono small", text: p.govLength && p.fps ? `${(p.govLength / p.fps).toFixed(1)} s` : "–" }),
            h("td", { class: "mono small", text: p.audio?.encoding ? `${p.audio.encoding}${p.audio.sampleRate ? ` ${p.audio.sampleRate / 1000} kHz` : ""}` : "–" })))))),
        h("dl", { class: "kv" },
          r.kind === "onvif" ? row("Camera", [dev.manufacturer, dev.model, dev.firmware ? `firmware ${dev.firmware}` : null].filter(Boolean).join(" · ") || "–") : [],
          row("Pan / tilt", ptz.works ? `Yes, over ONVIF${node.presets ? ` · ${node.presets} presets` : ""}${node.zoom ? " · zoom" : ""}` : ptz.supported ? `Reported, but not usable: ${ptz.reason || "unknown"}` : "No", ptz.works ? true : false),
          row("Microphone", ai.supported ? `Yes${ai.encoding ? ` (${ai.encoding}${ai.sampleRate ? ` ${ai.sampleRate / 1000} kHz` : ""})` : ""} · sent to Protect as AAC + Opus` : "No (Protect gets a silent track)", ai.supported ? true : false),
          row("Speaker / talk-back", ao.backchannel ? "ONVIF audio output (back-channel)" : dev.tapo ? "No ONVIF audio output; a Tapo talks back through go2rtc's tapo:// source (below)" : "No ONVIF audio output", ao.backchannel ? true : false),
          r.kind === "onvif" ? row("Imaging", img.supported ? (imgVals || "Yes") : "No", img.supported ? true : false) : [],
          r.kind === "onvif" ? row("Camera events", ev.topics?.length ? ev.topics.map((t) => t.split("/").pop()).join(", ") : ev.supported ? "Event service, no topics listed" : "No", ev.topics?.length ? true : false) : []),
        ...((plan.warnings || []).map((w) => h("p", { class: "small warntext", text: w })))),
      h("section", { class: "panel", "aria-labelledby": "to-h" },
        h("div", {}, h("h2", { id: "to-h", text: "Streams to Protect" }),
          h("p", { class: "muted small", style: "margin-top:4px", text: "Protect wants three sizes: High, Medium and Low. The Bridge proposes them from what the camera has, and can make a smaller one when it's missing." })),
        h("div", { class: "stack", style: "gap:12px;max-width:720px" }, ...CHANNELS.map((label, i) => h("label", { class: "field" }, label, selects[i]))),
        deriveBox,
        h("p", { class: "muted small", text: "Protect names High, Medium and Low once, at adoption, by sorting widths; the Bridge orders them by measured size." }),
        tapo ? h("label", { class: "field" }, "Tapo app password (optional, for new streams)", tapoIn,
          h("span", { class: "muted small", text: "With it, new streams read the camera through go2rtc's tapo:// source, which also carries the speaker: Protect's talk button then plays on the camera. Reused streams keep their source." })) : null),
      h("div", { class: "btnrow", style: "justify-content:space-between" },
        h("button", { type: "button", class: "btn", onclick: () => go(1) }, "Back"),
        h("button", { type: "button", class: "btn primary", onclick: () => {
          if (!state.picks[0]) { toast("Choose a High stream", "error"); return; }
          go(3);
        } }, "Next: name and model")));
  }

  // Step 3: the name, the UniFi model, pan-and-tilt and detection
  function step3() {
    const { r, plan } = found();
    const nameIn = h("input", { type: "text", placeholder: "Lobby", autocomplete: "off", value: state.name });
    const modelSel = h("select", {}, h("option", { value: "", text: "Loading models…" }));
    api("/api/unifi/camera-models").then((res) => {
      const models = res.models || [];
      const preferred = [state.model, ...(plan.modelAlternatives || []), "UVC_G4_DOME", "UVC_G4_BULLET", "UVC_G4_PTZ"].filter((m, i, a) => m && models.includes(m) && a.indexOf(m) === i);
      modelSel.replaceChildren(...[...preferred, ...models.filter((m) => !preferred.includes(m))].map((m) => h("option", { value: m, selected: m === state.model, text: prettyModel(m) })));
    }).catch((err) => modelSel.replaceChildren(h("option", { value: "", text: `Could not load models: ${err.message}` })));
    const modelNote = state.sim ? "A G4 Dome." : plan.modelReason ? `Chosen because ${plan.modelReason}. AI-series models unlock Protect's AI features but are not proven with the Bridge yet.` : "";
    const ptzBox = h("input", { type: "checkbox", checked: state.ptz, onchange: (e) => { state.ptz = e.target.checked; } });
    const frigateBox = h("input", { type: "checkbox", checked: state.frigate, onchange: (e) => { state.frigate = e.target.checked; } });

    body.replaceChildren(
      h("section", { class: "panel", style: "max-width:860px", "aria-labelledby": "nm-h" },
        h("h2", { id: "nm-h", tabindex: "-1", text: state.sim ? "Simulated camera" : "Name and model" }),
        state.sim ? h("p", { class: "muted", text: "Name it in Protect after adoption (for example SIM-03)." })
          : h("label", { class: "field" }, "Camera name (shown in Protect until you rename it; also names its streams)", nameIn),
        h("label", { class: "field" }, "Show in Protect as", modelSel),
        modelNote ? h("p", { class: "muted small", text: modelNote }) : null,
        r.ptz?.works ? h("label", { class: "check" }, ptzBox, h("span", { text: `Pan / tilt from Protect (ONVIF ${r.ptz.profile} on port ${r.ptz.port})` })) : null,
        state.sim ? null : h("label", { class: "check" }, frigateBox,
          h("span", {}, "Frigate detections", h("span", { class: "muted small", style: "display:block", text: "People, vehicles, animals (and sounds when the camera has a microphone) show in Protect as smart detections. Choose what to detect in Protect." })))),
      h("div", { class: "btnrow", style: "justify-content:space-between;max-width:860px" },
        h("button", { type: "button", class: "btn", onclick: () => go(state.sim ? 1 : 2) }, "Back"),
        h("button", { type: "button", class: "btn primary", onclick: () => {
          const name = state.sim ? "" : cleanName(nameIn.value);
          if (!state.sim && !name) { toast("Give the camera a name", "error"); nameIn.focus(); return; }
          if (!modelSel.value) { toast("Choose a model", "error"); return; }
          state.name = name; state.model = modelSel.value;
          go(4);
        } }, "Next: review")));
  }

  // Step 4: the plan once more, then create the streams and the settings file
  function step4() {
    const { r, profiles, byToken, optionLabel, derivePlan, tapo } = found();
    const videoTokens = (r.profiles || []).filter((p) => p.uri).map((p) => p.token);
    const progress = h("div", { class: "progress", role: "status" });
    const createBtn = h("button", { type: "button", class: "btn primary" }, "Create camera");
    const derived = derivePlan(); // fills the channels left empty, in order
    const missing = CHANNELS.map((_, i) => i).filter((i) => !state.picks[i]);
    const item = (label, value) => [h("dt", { text: label }), h("dd", { text: value })];

    async function measure(name, label) {
      for (let attempt = 1; attempt <= 10; attempt += 1) {
        progress.textContent = `Checking ${label} (${name})${attempt > 1 ? `, try ${attempt} of 10` : ""}…`;
        try {
          const report = await api(`/api/flightcheck/${encodeURIComponent(name)}?full=true&mac=random`);
          if (report?.summary?.video?.width) return report.summary;
        } catch { /* go2rtc may still be restarting */ }
        await new Promise((res) => setTimeout(res, 3000));
      }
      return {};
    }

    createBtn.addEventListener("click", async () => {
      const name = state.name;
      const picks = state.picks.filter(Boolean);
      const urlFor = (token) => (r.kind === "urls" ? state.urls[Number(token.replace(/^url/, ""))] : byToken[token]?.uri);
      createBtn.disabled = true;
      try {
        let streams;
        if (state.sim) {
          streams = picks.map((v, i) => ({ name: v.slice(2), role: CHANNELS[i] }));
        } else {
          progress.textContent = "Adding the streams to go2rtc (it restarts; video on other cameras pauses for a few seconds)…";
          const fps = profiles.find((p) => `p:${p.token}` === picks[picks.length - 1])?.fps;
          const res = await api("/api/onboarding/streams", { method: "POST", body: JSON.stringify({
            name, username: state.user, password: state.pass,
            tapoPassword: tapo ? state.tapoPass : "",
            channels: picks.map((v) => (v.startsWith("e:") ? { existing: v.slice(2) }
              : { uri: urlFor(v.slice(2)), tapo: tapo ? videoTokens.indexOf(v.slice(2)) : null })),
            derive: derived.map((d) => ({ ...d, fps: d.fps || fps })),
          }) });
          streams = res.streams || [];
        }
        const measured = [];
        for (const s of streams) measured.push({ name: s.name, summary: await measure(s.name, s.role) });
        progress.textContent = "Writing the camera settings…";
        const ptzCfg = state.ptz && r.ptz?.works ? { host: r.host, port: r.ptz.port, path: r.ptz.path, profile: r.ptz.profile, username: state.user, password: state.pass } : null;
        state.result = await api("/api/onboarding/settings", { method: "POST", body: JSON.stringify({
          name, model: state.model, streams: measured, mic: !!r.audioIn?.supported, frigate: state.frigate, ptz: ptzCfg,
        }) });
        state.file = state.result.filename;
        go(5);
      } catch (err) {
        progress.replaceChildren(h("span", { class: "err", text: err.message }));
        createBtn.disabled = false;
      }
    });

    body.replaceChildren(
      h("section", { class: "panel", style: "max-width:860px", "aria-labelledby": "rv-h" },
        h("h2", { id: "rv-h", tabindex: "-1", text: "Review" }),
        h("dl", { class: "kv" },
          item("Name", state.sim ? "Simulated camera (name it in Protect)" : state.name),
          item("Shown in Protect as", prettyModel(state.model)),
          CHANNELS.flatMap((label, i) => {
            const made = derived[missing.indexOf(i)];
            return item(label, state.picks[i] ? optionLabel(state.picks[i]) : made ? `Made by the Bridge: ${made.width}×${made.height}` : "None");
          }),
          r.ptz?.works ? item("Pan / tilt", state.ptz ? "From Protect, over ONVIF" : "Off") : [],
          state.sim ? [] : item("Frigate detections", state.frigate ? "On" : "Off"),
          tapo && state.tapoPass ? item("Talk-back", "Through go2rtc's tapo:// source") : []),
        h("div", { class: "note small", text: state.sim
          ? "Streams: test pattern at 1080p (High), 720p (Medium) and 360p (Low), shared with the other simulated cameras. The camera gets its own random MAC."
          : "The camera gets its own random MAC, so Protect sees a new device. Nothing changes on the camera itself." }),
        progress),
      h("div", { class: "btnrow", style: "justify-content:space-between;max-width:860px" },
        h("button", { type: "button", class: "btn", onclick: () => go(3) }, "Back"), createBtn));
  }

  // Step 5: start in the adoption slot and wait for Protect
  function step5() {
    const status = h("div", { class: "stack", style: "gap:12px", role: "status" });
    const startBtn = h("button", { type: "button", class: "btn primary" }, "Start and wait for adoption");
    const res = state.result || {};
    let watching = false;
    async function watch() {
      try {
        const d = await api(`/api/cameras/${encodeURIComponent(state.file)}/detail`);
        if (d.adopted && d.connected) {
          status.replaceChildren(pill({ text: "Adopted and connected", cls: "ok" }),
            h("p", {}, h("a", { href: `#/camera/${encodeURIComponent(state.file)}`, text: `Open ${d.name || state.name || "the camera"}` })));
          timers.forEach(clearInterval); timers = [];
        } else if (d.running) {
          status.replaceChildren(pill({ text: "Waiting for adoption", cls: "warn" }),
            h("p", {}, `In Protect, open UniFi Devices and click Adopt on the new ${prettyModel(state.model)}${state.name ? ` "${state.name}"` : ""}. It appears at this Bridge's IP.`));
        }
      } catch { /* keep waiting */ }
    }
    startBtn.addEventListener("click", async () => {
      startBtn.disabled = true;
      try {
        await api(`/api/cameras/${encodeURIComponent(state.file)}/start`, { method: "POST" });
        if (!watching) { watching = true; every(watch); }
      } catch (err) {
        status.replaceChildren(h("p", { class: "err", text: err.message }));
        startBtn.disabled = false;
      }
    });
    body.replaceChildren(h("section", { class: "panel", style: "max-width:860px", "aria-labelledby": "ad-h" },
      h("h2", { id: "ad-h", tabindex: "-1", text: "Adopt in Protect" }),
      h("p", { class: "muted" }, "Settings file ", h("span", { class: "mono", text: state.file }), " is ready. The camera uses the Bridge's single adoption slot; if another camera is being adopted, this one waits."),
      res.channels ? h("dl", { class: "kv" }, res.channels.flatMap((c) => [h("dt", { text: c.label }),
        h("dd", { class: "mono small", text: `${c.stream}${c.width ? ` · ${c.width}×${c.height}` : ""}` })]),
      h("dt", { text: "Pan / tilt" }), h("dd", { text: res.ptz ? "ONVIF" : "No" }),
      h("dt", { text: "Frigate" }), h("dd", { text: res.frigate ? "On" : "Off" })) : null,
      ...((res.warnings || []).map((w) => h("p", { class: "small warntext", text: w }))),
      h("div", {}, startBtn), status,
      h("p", { class: "muted small", text: "Adopting with one click from here needs Protect credentials in the Bridge; that comes in a later step." })));
  }

  go(1, false);
}

// ---------- logs (#/logs) ----------
// One view over the existing log endpoints: the Bridge and its cameras (GET /api/unifi/logs/sources, then
// /api/unifi/logs?source= for each), go2rtc (/api/go2rtc/logs) and the web page (/api/web/logs). Lines are parsed
// for their time and level, merged, filtered and shown newest first. Polled every 5 s unless paused; the list is
// redrawn only when it changed, and a reader who scrolled down keeps the line they were reading in place.
const LOG_SOURCES = [["all", "All"], ["bridge", "Bridge and cameras"], ["go2rtc", "go2rtc"], ["web", "Web page"]];
const LOG_LEVELS = [["all", "All levels"], ["warn", "Warnings and errors"]];
const LOG_FETCH = 500;   // lines asked from each source (an in-memory Bridge buffer holds 500)
const LOG_SHOW = 2000;   // lines drawn at most
const LOG_POLL_MS = 5000;
const LOG_LEVEL_WORD = {
  TRACE: "DEBUG", TRC: "DEBUG", DEBUG: "DEBUG", DBG: "DEBUG", INFO: "INFO", INF: "INFO",
  WARNING: "WARN", WARN: "WARN", WRN: "WARN", ERROR: "ERROR", ERR: "ERROR", CRITICAL: "ERROR", FATAL: "ERROR", FTL: "ERROR", PANIC: "ERROR", PNC: "ERROR",
};
// "2026-12-09 05:31:31,123 " or "05:31:31.123 "; go2rtc under Frigate has the s6 date and then its own clock
const LOG_CLOCK = /^\s*(?:(\d{4}-\d{2}-\d{2})[ T])?(\d{2}:\d{2}:\d{2})(?:[.,]\d+)?Z?\s+(?:\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s+)?/;
const LOG_WORD = /^\[?(TRACE|TRC|DEBUG|DBG|INFO|INF|WARNING|WARN|WRN|ERROR|ERR|CRITICAL|FATAL|FTL|PANIC|PNC)\]?(?:\s+|$)/i;
const LOG_LEVEL_CLS = { DEBUG: "lv-debug", INFO: "lv-info", WARN: "lv-warn", ERROR: "lv-error" };

// One line of text: its date (may be ""), time (may be ""), level ("" when it has none) and the rest.
function parseLogLine(text) {
  let rest = text;
  let date = "";
  let time = "";
  const clock = rest.match(LOG_CLOCK);
  if (clock) { date = clock[1] || ""; time = clock[2]; rest = rest.slice(clock[0].length); }
  let level = "";
  const word = rest.match(LOG_WORD);
  if (word) { level = LOG_LEVEL_WORD[word[1].toUpperCase()]; rest = rest.slice(word[0].length); }
  return { date, time, level, message: rest };
}

const localDay = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;

// The lines of one source, oldest first, as rows. A line without a level (a traceback, a wrapped message) belongs to
// the line before it; a line without a date gets today's, or yesterday's when its time is still to come.
function logRows(lines, source, label, title = "") {
  const now = new Date();
  const today = localDay(now);
  const yesterday = localDay(new Date(now.getTime() - 86400000));
  const clockNow = now.toTimeString().slice(0, 8);
  let last = { key: "", level: "" };
  return lines.map((text, i) => {
    const p = parseLogLine(text);
    const day = p.date || (p.time ? (p.time > clockNow ? yesterday : today) : "");
    const key = p.time ? `${day} ${p.time}` : last.key;
    const level = p.level || (p.time ? "INFO" : last.level || "INFO");
    last = { key, level };
    let message = p.time || p.level ? p.message : text;
    if (title && message.startsWith(`${title}: `)) message = message.slice(title.length + 2);
    return { key, i, source, label, title, shown: p.date ? `${p.date} ${p.time}` : p.time, level, message, text };
  });
}

// Newest first. Lines of one source keep their own order; sources are merged by time.
function mergeLogRows(groups) {
  return groups.flat().sort((a, b) => (a.key !== b.key ? (a.key < b.key ? 1 : -1)
    : a.source !== b.source ? (a.source < b.source ? -1 : 1) : b.i - a.i));
}

// A log view: an optional source filter, a level filter, search, pause and download, newest first. jobs(source, say)
// gives [label, async () => [rows of one source, ...]] pairs for the chosen source; say(sentence) reports a source
// that answered without lines. active() is false while the view is not on screen, so it is not polled then.
function logViewer({ sources = null, jobs, fileName, active = () => true, caption = "Log lines" }) {
  const state = { source: "all", level: "all", query: "", paused: false };
  let rows = [];         // every line fetched, newest first
  let problems = [];     // a sentence per source that did not load
  let loading = false;

  const lead = h("p", { class: "subline", text: "Newest first · follows new lines" });
  const pauseBtn = h("button", { type: "button", class: "btn", "aria-pressed": "false", onclick: () => {
    state.paused = !state.paused;
    pauseBtn.setAttribute("aria-pressed", String(state.paused));
    pauseBtn.replaceChildren(state.paused ? "Resume" : "Pause");
    lead.textContent = state.paused ? "Newest first · paused" : "Newest first · follows new lines";
    if (!state.paused) load();
  } }, "Pause");
  const downloadBtn = h("button", { type: "button", class: "btn", onclick: download }, "Download");
  const segs = (list, key, label) => {
    const group = h("div", { class: "segs", role: "group", "aria-label": label });
    for (const [id, text] of list) {
      group.append(h("button", { type: "button", class: "segbtn", "data-id": id, "aria-pressed": String(state[key] === id), onclick: () => {
        state[key] = id;
        group.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.id === id)));
        if (key === "source") load(true); else draw();
      } }, text));
    }
    return group;
  };
  const search = h("input", { type: "search", class: "logsearch", placeholder: "Search the logs", "aria-label": "Search the logs", autocomplete: "off",
    oninput: () => { state.query = search.value.trim().toLowerCase(); draw(); } });
  const note = h("p", { class: "err wide", role: "status" });
  const count = h("p", { class: "small muted", style: "margin:0" });
  const tbody = h("tbody");
  const nothing = h("p", { class: "empty", hidden: true });
  const table = h("table", { class: "logtable" },
    h("caption", { class: "sr", text: `${caption}, newest first` }),
    h("thead", {}, h("tr", {}, ["Time", "Level", "Source", "Message"].map((t) => h("th", { scope: "col", text: t })))),
    tbody);
  const body = [
    sources ? segs(sources, "source", "Source") : null,
    h("div", { class: "logbar" }, segs(LOG_LEVELS, "level", "Level"), search),
    note,
    h("section", { class: "logbox", "aria-label": caption }, h("div", { class: "tablewrap" }, table), nothing),
    count].filter(Boolean);

  function shownRows() {
    const q = state.query;
    return rows.filter((r) => (state.level === "all" || r.level === "WARN" || r.level === "ERROR")
      && (!q || r.text.toLowerCase().includes(q) || r.label.toLowerCase().includes(q)));
  }

  function draw() {
    const list = shownRows();
    const drawn = list.slice(0, LOG_SHOW);
    note.textContent = problems.join(" ");
    count.textContent = !rows.length ? "" : list.length > drawn.length ? `Showing the newest ${LOG_SHOW} of ${list.length} lines.`
      : `${plural(list.length, "line")}${list.length === rows.length ? "" : ` of ${rows.length}`}.`;
    const sig = [state.source, state.level, state.query, list.length, drawn[0]?.text, drawn[0]?.source, drawn[drawn.length - 1]?.text];
    put(tbody, sig, () => {
      // keep the line a reader scrolled to where it is when new lines arrive above it
      let anchor = null;
      if (table.getBoundingClientRect().top < 0) {
        const tr = [...tbody.rows].find((r) => r.getBoundingClientRect().bottom > 0);
        if (tr) anchor = { key: tr.dataset.k, top: tr.getBoundingClientRect().top };
      }
      const keyOf = (r) => `${r.source}|${r.key}|${r.text}`;
      tbody.replaceChildren(...drawn.map((r) => h("tr", { "data-k": keyOf(r) },
        h("td", { class: "logtime", text: r.shown || "–" }),
        h("td", { class: `loglevel ${LOG_LEVEL_CLS[r.level] || ""}`, text: r.level }),
        h("td", { class: "logsrc", title: r.title || null, text: r.label }),
        h("td", { class: "logmsg", text: r.message }))));
      if (anchor) {
        const tr = [...tbody.rows].find((x) => x.dataset.k === anchor.key);
        if (tr) window.scrollBy(0, tr.getBoundingClientRect().top - anchor.top);
      }
    });
    nothing.textContent = loading && !rows.length ? "Loading…" : rows.length ? "No lines match." : "No log lines yet.";
    nothing.hidden = drawn.length > 0;
    table.hidden = !drawn.length;
  }

  // fresh: the source changed, so the old lines go at once
  async function load(fresh = false) {
    if (loading && !fresh) return;
    loading = true;
    const want = state.source;
    if (fresh) { rows = []; problems = []; delete tbody.dataset.drawn; draw(); }
    const said = [];
    const list = jobs(want, (sentence) => said.push(sentence));
    const found = [];
    const failed = [];
    const results = await Promise.allSettled(list.map(([, fn]) => fn()));
    results.forEach((r, n) => {
      if (r.status === "fulfilled") found.push(...r.value);
      else failed.push(`${list[n][0]}: could not load (${why(r.reason)}).`);
    });
    loading = false;
    if (state.source !== want || !view.contains(tbody)) return; // the source changed or another page opened meanwhile
    rows = mergeLogRows(found);
    problems = [...failed, ...said];
    draw();
  }

  function download() {
    const list = shownRows();
    if (!list.length) { toast("No lines to download", "error"); return; }
    const many = new Set(list.map((r) => r.source)).size > 1;
    const text = list.map((r) => (many ? `[${r.label}] ${r.text}` : r.text)).join("\n");
    const url = URL.createObjectURL(new Blob([`${text}\n`], { type: "text/plain" }));
    const stamp = new Date().toISOString().slice(0, 19).replace(/[-:]/g, "").replace("T", "-");
    const a = h("a", { href: url, download: `${fileName(state.source)}-${stamp}.txt` });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function start() {
    draw();
    if (active()) load();
    timers.push(setInterval(() => { if (active() && !state.paused && !document.hidden) load(); }, LOG_POLL_MS));
  }

  return { lead, actions: [pauseBtn, downloadBtn], body, load, start };
}

const logSourceNames = (res) => (res.sources || []).map((x) => (typeof x === "string" ? x : x.name)).filter(Boolean);
const macKey = (mac) => String(mac || "").replace(/[^0-9A-Fa-f]/g, "").toUpperCase();
const wssMac = (src) => (src.startsWith("wss.") ? macKey(src.slice(4).split(".")[0]) : "");

async function bridgeLogRows() {
  const [srcRes, camRes] = await Promise.all([api("/api/unifi/logs/sources"), api("/api/cameras").catch(() => ({ cameras: [] }))]);
  const names = Object.fromEntries((camRes.cameras || []).map((c) => [macKey(c.mac), camLabel(c)]));
  return Promise.all(logSourceNames(srcRes).map(async (src) => {
    const res = await api(`/api/unifi/logs?source=${encodeURIComponent(src)}&lines=${LOG_FETCH}`);
    const mac = wssMac(src);
    return logRows(res.lines || [], `bridge:${src}`, mac ? names[mac] || mac : "Bridge", src);
  }));
}

async function fileLogRows(path, source, label, say) {
  const res = await api(`${path}?lines=${LOG_FETCH}`);
  if (res.log_to_disk === false && !(res.lines || []).length) say(`${label}: saving this log is off, so there are no lines.`);
  return [logRows(res.lines || [], source, label)];
}

// One camera's own log: the Bridge's buffers wss.<MAC> (its connection to Protect) and wss.<MAC>.tcp_in / .tcp_out
// (the messages each way, Unifi/services/runtime.py).
const CAMERA_LOG_PARTS = { "": "Protect link", tcp_in: "From Protect", tcp_out: "To Protect" };
async function cameraLogRows(mac) {
  const want = macKey(mac);
  const res = await api("/api/unifi/logs/sources?prefix=wss.");
  const mine = logSourceNames(res).filter((src) => want && wssMac(src) === want);
  return Promise.all(mine.map(async (src) => {
    const part = src.slice(4).split(".").slice(1).join(".");
    const lines = await api(`/api/unifi/logs?source=${encodeURIComponent(src)}&lines=${LOG_FETCH}`);
    return logRows(lines.lines || [], `bridge:${src}`, CAMERA_LOG_PARTS[part] || part, src);
  }));
}

function renderLogs() {
  const logs = logViewer({
    sources: LOG_SOURCES,
    fileName: (source) => `bridge-logs-${source}`,
    jobs: (want, say) => [
      (want === "all" || want === "bridge") && ["Bridge and cameras", bridgeLogRows],
      (want === "all" || want === "go2rtc") && ["go2rtc", () => fileLogRows("/api/go2rtc/logs", "go2rtc", "go2rtc", say)],
      (want === "all" || want === "web") && ["Web page", () => fileLogRows("/api/web/logs", "web", "Web", say)],
    ].filter(Boolean),
  });
  view.replaceChildren(pageHead("Logs", logs.lead, ...logs.actions), ...logs.body);
  logs.start();
}

// ---------- status ----------
// #/ (and the old #/health): overall line, the container, the hardware (hardwareCard above), one card per camera,
// modules and sensors, what needs attention. Data: GET /api/bridge/health (Web/bridge_health.py) and /api/cameras every 5 s, the modules and
// sensors every 15 s. Everything is drawn in place or only when it changed, so a poll never takes the focus.
const STATUS_POLL_MS = 5000;
// The footer's links: the public repository on GitHub.
const REPO = "https://github.com/redalert11/unifi-cam-proxy";
const LINKS = { docs: `${REPO}#readme`, source: REPO, issues: `${REPO}/issues` };

// An outside page opens in a new tab, so the Status page keeps running.
const footLink = (href, text) => h("a", { href, text, target: "_blank", rel: "noopener noreferrer" });

function fmtAge(s) {
  if (s == null) return "never";
  const n = Math.round(s);
  if (n < 3600) return fmtWait(n);
  if (n < 86400) return `${Math.floor(n / 3600)} h ${Math.floor((n % 3600) / 60)} min`;
  return `${Math.floor(n / 86400)} d ${Math.floor((n % 86400) / 3600)} h`;
}
const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

// A stream is sending when its forwarder to Protect runs and has written lately (bridge_health: not "bad").
const streamSending = (ch) => !!ch.forwarder?.running && ch.forwarder.lastWriteAgo != null && ch.level !== "bad";

// The chip of one container row (the State column).
function serviceChip(r) {
  if (r.level === "unknown") return { text: "Not reported", cls: "off" };
  if (r.key === "frigate-ws") return r.level === "ok" ? { text: "Connected", cls: "ok" } : { text: "Disconnected", cls: "warn" };
  if (r.key === "gpu" && r.level === "ok") {
    const busy = /^(\S+ busy)/.exec(r.text || "");
    return { text: busy ? busy[1] : "Up", cls: "ok" };
  }
  return { ok: { text: "Up", cls: "ok" }, warn: { text: "Warning", cls: "warn" }, bad: { text: "Down", cls: "bad" } }[r.level]
    || { text: r.level, cls: "off" };
}

// What to do about a container problem (Needs attention).
const SERVICE_HELP = {
  go2rtc: "go2rtc runs inside this container and carries every stream. If it stays down, restart the container and look at the go2rtc log.",
  frigate: "Frigate runs inside this container. Without it there is no detection; video to Protect keeps flowing. If it stays down, restart the container.",
  "frigate-ws": "Detections don't reach Protect until the Bridge reconnects to Frigate, which it does by itself. If it stays down, look at the web log.",
};
const CAMERA_HELP = "Open the camera to see which part is affected. The Bridge retries by itself; look at its log if it stays.";

// ---------- hardware card (Status) ----------
// What Frigate's detection and video decoding run on (docs/gui-refresh.md "Hardware", docs/frigate.md "Hardware",
// Web/hardware_api.py). GET /api/hardware probes the runtimes on every call, so it is asked when the page opens, after
// a change or a speed test, and then only every 2 minutes. A change is confirmed in the card before it is sent,
// because it restarts Frigate. Selects, buttons and the confirm box are kept between draws: a refresh never takes
// the focus, and never changes a select the owner is about to change.
const HW_POLL_MS = 120000;
const HW_KIND = { igpu: "Intel iGPU", npu: "Intel NPU", nvidia: "NVIDIA GPU", cpu: "CPU" };
const HW_ROLES = [["detection", "Detection"], ["decoding", "Video decoding"]];
const HW_RESTART = "Frigate restarts: detection pauses for about 20 s, video to Protect keeps flowing.";
const fmtMs = (ms) => `${Number(ms).toFixed(1)} ms`;

// The devices one role can choose from, and whether each can be used for it now. The NPU only detects.
function hwOptions(hw, role) {
  return (hw.devices || []).filter((d) => role === "detection" || d.decode)
    .map((d) => ({ id: d.id, name: d.name, available: role === "detection" ? !!d.available : !!d.decode?.available }));
}
const hwName = (hw, id) => (hw.devices || []).find((d) => d.id === id)?.name || HW_KIND[id] || id;

// "Automatic is using Intel iGPU · 8.0 ms per detection", or that the chosen device is gone.
function hwUsingLine(hw, role) {
  const r = hw[role] || {};
  const dev = (hw.devices || []).find((d) => d.id === r.using);
  const extra = [];
  if (role === "detection" && r.detectMs != null) extra.push(`${fmtMs(r.detectMs)} per detection`);
  if (role === "decoding" && dev?.busy != null) extra.push(`${Math.round(dev.busy)}% busy`);
  const using = [hwName(hw, r.using), ...extra].join(" · ");
  if (r.fellBack) return { level: "warn", text: `${hwName(hw, r.choice)} is not available any more, so Automatic is in use: ${using}` };
  return { level: "ok", text: r.choice === "auto" ? `Automatic is using ${using}` : `Using ${using}` };
}

// Paths and file names in a "missing" sentence, set in the code font.
function hwMissing(text) {
  return text.replace(/^./, (c) => c.toUpperCase()).split(/(\/dev\/\S+|\S+\.onnx|docs\/[\w.-]+\.md)/).map((part, i) => (i % 2 ? h("code", { class: "mono", text: part }) : part));
}

function hwRow(hw, d) {
  const roles = HW_ROLES.filter(([role]) => hw[role]?.using === d.id).map(([, label]) => label.toLowerCase());
  const usable = !!d.available || !!d.decode?.available;
  const chip = roles.length ? { text: "In use", cls: "ok" } : usable ? { text: "Ready", cls: "info" } : { text: "Not available", cls: "off" };
  const notes = [];
  if (roles.length) notes.push(roles.join(" and ").replace(/^./, (c) => c.toUpperCase()));
  if (d.busy != null) notes.push(`${Math.round(d.busy)}% busy`);
  const decodeMissing = d.decode && !d.decode.available ? d.decode.missing : null;
  const missing = [];
  if (!d.available && d.missing) missing.push(d.decode?.available ? `Detection: ${d.missing}` : d.missing);
  if (decodeMissing && decodeMissing !== d.missing) missing.push(d.available ? `Decoding: ${decodeMissing}` : decodeMissing);
  if (!notes.length && !missing.length && d.id === "cpu") notes.push("Always available; the slowest");
  const detect = d.detectMs != null ? h("td", { class: "num", text: fmtMs(d.detectMs) })
    : h("td", { class: "muted", text: d.available ? "Not tested" : "–" });
  return h("tr", { "data-device": d.id },
    h("th", { scope: "row" }, d.name, h("span", { class: "sub", text: d.name !== HW_KIND[d.kind] ? HW_KIND[d.kind] || "" : "" })),
    h("td", {}, pill(chip)),
    detect,
    h("td", { class: "muted" }, notes.join(" · "),
      missing.map((m) => h("div", { class: notes.length ? "hwmissing" : null }, hwMissing(m)))));
}

function hardwareCard() {
  let hw = null, loadError = "", busy = ""; // busy: "apply" or "test" while that request runs
  const pending = {}; // role -> the choice waiting for the owner's OK
  let shownSig = null;

  const testBtn = h("button", { type: "button", class: "btn", disabled: true, onclick: () => runTest() }, "Test speed");
  const testNote = h("span", { role: "status" });
  const testClock = h("span", { "aria-hidden": "true" }); // the seconds, outside the live region
  const testLine = h("p", { class: "small dim" }, testNote, " ", h("span", { class: "num" }, testClock));
  const fields = HW_ROLES.map(([role, label]) => {
    const select = h("select", { id: `hw-${role}`, disabled: true, onchange: () => choose(role, select.value) });
    const using = h("span", { class: "hwusing", "data-level": "unknown" });
    const node = h("div", { class: "field" }, h("label", { for: `hw-${role}`, text: label }), select, using);
    return { role, label, select, using, node };
  });
  const confirmText = h("p", { style: "margin:0" });
  const applyBtn = h("button", { type: "button", class: "btn primary sm", onclick: () => apply() }, "Change and restart Frigate");
  const cancelBtn = h("button", { type: "button", class: "btn sm", onclick: () => cancel() }, "Cancel");
  const confirmBox = h("div", { class: "hwconfirm", role: "group", "aria-label": "Confirm the hardware change", hidden: true },
    confirmText, h("p", { class: "small dim", text: HW_RESTART }), h("div", { class: "btnrow" }, applyBtn, cancelBtn));
  const result = h("p", { class: "small", role: "status" });
  const problem = h("p", { class: "err wide", role: "alert", style: "margin:0" });
  const rows = h("tbody", {}, h("tr", {}, h("td", { colspan: "4", class: "muted", text: "Loading…" })));

  const node = h("section", { class: "panel", "aria-labelledby": "hw-h" },
    h("div", { class: "cardtop" },
      h("div", { class: "cardtitle grow" }, h("h2", { id: "hw-h", text: "Hardware" }),
        h("p", { class: "small dim", text: `What runs detection and decodes the video. Changing it restarts Frigate: detection pauses for about 20 s, video to Protect keeps flowing.` })),
      testBtn),
    h("div", { class: "hwbody" },
      h("div", { class: "hwfields" }, fields.map((f) => f.node)),
      confirmBox, problem, result, testLine),
    h("div", { class: "tablewrap" }, h("table", { class: "svc hwtable" },
      h("caption", { class: "sr", text: "Devices" }),
      h("thead", {}, h("tr", {}, h("th", { scope: "col", style: "width:26%", text: "Device" }),
        h("th", { scope: "col", style: "width:16%", text: "Available" }), h("th", { scope: "col", style: "width:16%", text: "Detection" }),
        h("th", { scope: "col", text: "Notes" }))),
      rows)));

  function drawFields() {
    for (const f of fields) {
      if (!hw) { f.select.disabled = true; continue; }
      const opts = hwOptions(hw, f.role);
      const choice = hw[f.role]?.choice || "auto";
      const sig = JSON.stringify(opts);
      if (f.select.dataset.drawn !== sig) {
        f.select.dataset.drawn = sig;
        f.select.replaceChildren(h("option", { value: "auto", text: "Automatic" }),
          ...opts.map((o) => h("option", { value: o.id, disabled: !o.available, text: o.available ? o.name : `${o.name} (not available)` })));
        f.select.value = pending[f.role] ?? choice;
      }
      if (!(f.role in pending) && document.activeElement !== f.select) f.select.value = choice;
      f.select.disabled = busy === "apply";
      const line = hwUsingLine(hw, f.role);
      f.using.dataset.level = line.level;
      if (f.using.textContent !== line.text) {
        f.using.replaceChildren(h("span", { class: `dot ${line.level}`, "aria-hidden": "true" }), line.text);
      }
    }
  }

  function drawTable() {
    if (!hw) {
      const sig = JSON.stringify(["failed", loadError]);
      if (loadError && shownSig !== sig) {
        shownSig = sig;
        rows.replaceChildren(h("tr", {}, h("td", { colspan: "4", class: "err", style: "max-width:none", text: `Could not load the hardware: ${loadError}` })));
      }
      return;
    }
    const sig = JSON.stringify([hw.devices, hw.detection?.using, hw.decoding?.using]);
    if (shownSig === sig) return;
    shownSig = sig;
    rows.replaceChildren(...(hw.devices || []).map((d) => hwRow(hw, d)));
  }

  function draw() {
    drawFields(); drawTable();
    testBtn.disabled = !hw || !!busy;
    testBtn.setAttribute("aria-busy", busy === "test" ? "true" : "false");
    applyBtn.disabled = cancelBtn.disabled = busy === "apply";
    testLine.hidden = !testNote.textContent && !testClock.textContent;
  }

  function choose(role, value) {
    const current = hw?.[role]?.choice || "auto";
    if (value === current) delete pending[role]; else pending[role] = value;
    result.textContent = ""; problem.textContent = "";
    const parts = HW_ROLES.filter(([r]) => r in pending)
      .map(([r, label]) => `${label}: ${pending[r] === "auto" ? "Automatic" : hwName(hw, pending[r])}`);
    confirmText.textContent = parts.length ? `Change ${parts.join(", ")}?` : "";
    confirmBox.hidden = !parts.length;
  }

  // When the confirm box goes away with the focus in it, the focus goes back to the (first) select that was changed.
  function closeConfirm(roles, hadFocus = confirmBox.contains(document.activeElement)) {
    const back = hadFocus ? fields.find((f) => roles.includes(f.role))?.select : null;
    for (const role of roles) delete pending[role];
    confirmBox.hidden = true;
    return back;
  }

  function cancel() {
    const back = closeConfirm(Object.keys(pending));
    drawFields();
    back?.focus();
  }

  async function apply() {
    const body = { ...pending };
    if (!Object.keys(body).length) return;
    const hadFocus = confirmBox.contains(document.activeElement); // a disabled button loses it while the request runs
    busy = "apply"; applyBtn.textContent = "Changing…"; problem.textContent = ""; draw();
    let back = null, refused = false;
    try {
      const res = await api("/api/hardware", { method: "POST", body: JSON.stringify(body) });
      back = closeConfirm(Object.keys(body), hadFocus);
      hw = res; loadError = "";
      result.className = `small ${res.error ? "warntext" : "oktext"}`;
      result.textContent = res.error ? `Saved, but not applied yet: ${res.error}`
        : res.restarted ? "Saved. Frigate is restarting: detection is back in about 20 s."
          : res.applied ? "Saved. Frigate's config did not need to change." : "Saved.";
    } catch (err) {
      back = closeConfirm(Object.keys(body), hadFocus);
      refused = true;
      problem.textContent = `Not changed: ${why(err)}`;
    } finally {
      busy = ""; applyBtn.textContent = "Change and restart Frigate";
      if (node.isConnected) { draw(); back?.focus(); }
    }
    if (refused) load(); // what is available may have changed since the page asked
  }

  async function runTest() {
    if (busy) return;
    busy = "test"; result.textContent = ""; problem.textContent = "";
    const count = hw ? hw.devices.filter((d) => d.available).length : 0;
    testNote.textContent = `Testing the speed on ${plural(count, "available device")}. This can take a minute; the page stays usable.`;
    const started = Date.now();
    testClock.textContent = "0 s";
    const clock = setInterval(() => { testClock.textContent = fmtWait(Math.round((Date.now() - started) / 1000)); }, 1000);
    timers.push(clock);
    draw();
    try {
      const res = await api("/api/hardware/test", { method: "POST" });
      hw = res; loadError = "";
      const timed = (res.devices || []).filter((d) => d.detectMs != null);
      const failed = (res.devices || []).filter((d) => d.available && d.detectMs == null);
      testNote.textContent = timed.length
        ? `Tested: ${timed.map((d) => `${d.name} ${fmtMs(d.detectMs)}`).join(", ")}.${failed.length ? ` No time from ${failed.map((d) => d.name).join(", ")}: see the web log.` : ""}`
        : "The speed test gave no times. The web log says why.";
    } catch (err) {
      testNote.textContent = "";
      problem.textContent = `The speed test failed: ${why(err)}`;
    } finally {
      clearInterval(clock);
      testClock.textContent = "";
      busy = "";
      if (node.isConnected) draw();
    }
  }

  async function load() {
    if (busy || document.hidden) return;
    try { hw = await api("/api/hardware"); loadError = ""; } catch (err) { if (!hw) loadError = why(err); }
    if (node.isConnected && !busy) draw();
  }

  return { node, start: () => { load(); timers.push(setInterval(load, HW_POLL_MS)); } };
}

function renderStatus() {
  document.title = "Status · UniFi Bridge";
  const checked = h("p", { class: "subline", text: "Loading…" });
  // The strip (DESIGN.md "Bridge pages"): the overall state, then cameras, streams and services, each said once.
  const overallTitle = h("strong", { text: "Checking…" });
  const overallText = h("span", { class: "cell-sub" });
  const figCams = h("b", { text: "–" }), figStreams = h("b", { text: "–" }), figServices = h("b", { text: "–" });
  const subCams = h("span", { class: "cell-sub" }), subStreams = h("span", { class: "cell-sub" }), subServices = h("span", { class: "cell-sub" });
  const cell = (label, value, sub, cls = "cell figure") => h("div", { class: cls }, h("span", { class: "eyebrow", text: label }), value, sub);
  const overall = h("section", { class: "overall", "aria-label": "Overall", "data-level": "unknown" },
    cell("Bridge", h("div", { class: "overall-state" }, h("span", { class: "lamp", "aria-hidden": "true" }), overallTitle), overallText, "cell"),
    cell("Cameras", figCams, subCams),
    cell("Streams", figStreams, subStreams),
    cell("Services", figServices, subServices));
  // Shown only while the health check does not answer: what happened, what to do, the button for it (rule 3).
  const bannerText = h("span", { class: "small" });
  const banner = h("div", { class: "banner bad", role: "alert", hidden: true },
    h("div", {}, h("strong", { text: "The Bridge's health check does not answer" }), bannerText),
    h("a", { class: "btn sm", href: "#/logs" }, "Open logs"));
  const services = h("tbody", {}, h("tr", {}, h("td", { colspan: "3", class: "muted", text: "Loading…" })));
  const camGrid = h("div", { class: "camcards" }, h("p", { class: "muted", text: "Loading…" }));
  const modList = h("div", { class: "sumlist" }, h("span", { class: "muted", text: "Loading…" }));
  const senList = h("div", { class: "sumlist" }, h("span", { class: "muted", text: "Loading…" }));
  const attention = h("div", { class: "sumlist" });
  const attentionBox = h("section", { class: "panel", "aria-labelledby": "att-h", hidden: true },
    h("h2", { id: "att-h", text: "Needs attention" }), attention);
  const footVersion = h("span", { text: "UniFi Bridge · not affiliated with Ubiquiti" });
  const hardware = hardwareCard();

  view.replaceChildren(
    pageHead("Status", checked, h("a", { class: "btn quiet", href: "#/logs" }, "Open logs")),
    banner,
    overall,
    attentionBox,
    h("section", { "aria-labelledby": "cam-h", class: "panel" },
      h("div", { class: "cardhead" }, h("h2", { id: "cam-h", text: "Cameras" }), h("a", { class: "small", href: "#/cameras", text: "All cameras" })),
      camGrid),
    h("section", { class: "panel", "aria-labelledby": "ct-h" },
      h("div", { class: "cardhead" }, h("h2", { id: "ct-h", text: "Container" }),
        h("span", { class: "muted small", text: "One container: the Bridge, go2rtc and Frigate" })),
      h("div", { class: "tablewrap" }, h("table", { class: "svc" },
        h("thead", {}, h("tr", {}, h("th", { scope: "col", style: "width:22%", text: "Service" }),
          h("th", { scope: "col", style: "width:14%", text: "State" }), h("th", { scope: "col", text: "Details" }))),
        services))),
    hardware.node,
    h("div", { class: "sumgrid" },
      h("section", { class: "panel sumcard", "aria-labelledby": "mod-h" },
        h("div", { class: "cardhead" }, h("h2", { id: "mod-h", text: "Modules" }), h("a", { class: "small", href: "#/modules", text: "Manage" })),
        modList),
      h("section", { class: "panel sumcard", "aria-labelledby": "sen-h" },
        h("div", { class: "cardhead" }, h("h2", { id: "sen-h", text: "Sensors" }),
          h("a", { class: "small", href: "#/sensors", "data-sensors-link": "", text: "Open" })),
        senList)),
    h("footer", { class: "foot" }, footVersion,
      h("span", { class: "footlinks" }, footLink(LINKS.docs, "Documentation"), footLink(LINKS.source, "Source code"),
        footLink(LINKS.issues, "Report a problem"))),
  );

  let health = null, camList = null, sys = null, esp = null, alarms = null;
  let checkedAt = null, failed = "";
  const drawn = {}; // section -> what it shows; the same again is not redrawn
  const once = (key, value, fn) => { const s = JSON.stringify(value); if (drawn[key] !== s) { drawn[key] = s; fn(); } };
  const cards = new Map(); // settings file -> card, kept between polls so a focused card stays

  function tick() {
    const ago = checkedAt ? (Date.now() - checkedAt) / 1000 : null;
    checked.textContent = failed ? (checkedAt ? `Last checked ${fmtAge(ago)} ago` : "")
      : ago == null ? "Loading…" : `Checked ${ago < 2 ? "just now" : `${fmtAge(ago)} ago`} · refreshes every 5 s`;
    checked.hidden = !checked.textContent;
  }

  function camCard(settings) {
    const name = h("strong", { class: "camcard-name" });
    const chip = h("span");
    const what = h("span", { class: "muted small" });
    const figs = [0, 1, 2].map(() => ({ value: h("span", { class: "camfig-v" }), label: h("span") }));
    const node = h("a", { class: "card camcard", href: `#/camera/${encodeURIComponent(settings)}` },
      h("div", { class: "camcard-head" }, name, chip), what,
      h("div", { class: "camfigs" }, figs.map((f) => h("div", {}, f.value, f.label))));
    function draw(c, cam) {
      const state = cam ? camState(cam, camList.adoption_slot) : { text: c.running ? "Running" : "Stopped", cls: c.running ? "ok" : "off" };
      name.textContent = c.name;
      chip.replaceChildren(pill(state));
      const gone = cam && sourceGone(cam);
      what.textContent = gone && cam.source.since != null ? `Not answering ${goneSince(cam)}` : c.model ? `Shown as ${c.model}` : "";
      const chans = c.running ? c.channels || [] : [];
      const det = c.frigate || {};
      const values = [
        [c.running ? `${chans.filter(streamSending).length}/${chans.length}` : "–", "streams"],
        [!c.running ? "–" : det.level === "off" ? "Off" : det.detectionFps != null ? `${det.detectionFps} fps` : "–", "detection"],
        [c.running && c.protect?.connected && c.protect.connectedFor != null ? fmtAge(c.protect.connectedFor) : "–", "connected"],
      ];
      values.forEach(([v, l], i) => {
        if (figs[i].value.textContent !== v) figs[i].value.textContent = v;
        figs[i].label.textContent = l;
      });
    }
    return { node, draw };
  }

  const noHealth = (key, node, text) => once(key, ["failed", failed], () => {
    if (key === "cams") cards.clear();
    node.replaceChildren(h("p", { class: "muted", text }));
  });

  function drawCameras() {
    if (!health) {
      if (failed) noHealth("cams", camGrid, "The cameras show here again when the health check answers. Their list is on the Cameras page.");
      return;
    }
    const byFile = Object.fromEntries((camList?.cameras || []).map((c) => [c.settings, c]));
    const list = health.cameras || [];
    if (!list.length) {
      cards.clear();
      once("cams", "empty", () => camGrid.replaceChildren(h("p", { class: "empty", style: "grid-column:1/-1" },
        h("a", { href: "#/add", text: "Add a camera" }), " and it shows here, and in Protect as a UniFi camera.")));
      return;
    }
    const order = list.map((c) => c.settings);
    for (const c of list) if (!cards.has(c.settings)) cards.set(c.settings, camCard(c.settings));
    for (const key of [...cards.keys()]) if (!order.includes(key)) cards.delete(key);
    once("cams", order, () => camGrid.replaceChildren(...order.map((k) => cards.get(k).node)));
    for (const c of list) cards.get(c.settings).draw(c, byFile[c.settings]);
  }

  function drawOverall() {
    banner.hidden = !(failed && !health);
    if (!banner.hidden) bannerText.textContent = `${failed}. The page tries again every 5 s; the logs may say why.`;
    if (!health) {
      overall.dataset.level = "unknown";
      overallTitle.textContent = failed ? "Not known" : "Checking…";
      overallText.textContent = "";
      for (const fig of [figCams, figStreams, figServices]) fig.textContent = "–";
      for (const sub of [subCams, subStreams, subServices]) sub.textContent = "";
      return;
    }
    const cams = health.cameras || [];
    const running = cams.filter((c) => c.running);
    const connected = running.filter((c) => c.protect?.connected).length;
    const chans = running.flatMap((c) => c.channels || []);
    const rows = (health.container || []).filter((r) => r.level !== "unknown");
    const up = rows.filter((r) => r.level === "ok").length;
    const issues = attentionItems().length;
    const level = health.level === "bad" ? "bad" : health.level === "warn" ? "warn" : "ok";
    overall.dataset.level = level;
    // Healthy: the plain facts (Running, and for how long), no "all good" note (DESIGN.md rule 3).
    const uptime = (health.container || []).find((r) => r.key === "bridge")?.text || "";
    overallTitle.textContent = !cams.length ? "No cameras yet"
      : { ok: "Running", warn: "Something needs a look", bad: "Something is not working" }[level];
    overallText.textContent = !cams.length ? "Add a camera to get started"
      : issues ? `${plural(issues, "thing")} to look at below` : level === "ok" ? uptime : "";
    figCams.textContent = `${connected}/${running.length}`;
    subCams.textContent = [`connected to Protect`, cams.length > running.length ? `${cams.length - running.length} stopped` : null].filter(Boolean).join(" · ");
    figStreams.textContent = `${chans.filter(streamSending).length}/${chans.length}`;
    subStreams.textContent = "sending to Protect";
    figServices.textContent = `${up}/${rows.length}`;
    subServices.textContent = "up"; // which ones are not: the Container table, and Needs attention says what to do
  }

  function drawServices() {
    if (!health) {
      if (failed) once("svc", ["failed", failed], () => services.replaceChildren(
        h("tr", {}, h("td", { colspan: "3", class: "muted", text: "The services show here again when the health check answers." }))));
      return;
    }
    const on = (modules || []).filter((m) => m.enabled).map((m) => m.name);
    const rows = (health.container || []).map((r) => {
      let text = r.text || "";
      if (r.key === "gpu") text = text.replace(/^\S+ busy( · )?/, "") || (r.level === "ok" ? "" : text);
      if (r.key === "bridge") {
        text = [text, sys?.version ? `v${sys.version}` : null, plural((health.cameras || []).length, "camera"),
          modules ? `modules: ${on.join(", ") || "none on"}` : null].filter(Boolean).join(" · ");
      }
      return { label: r.label, chip: serviceChip(r), text };
    }); // a problem's reasons are under Needs attention, with what to do: not again here (DESIGN.md rule 2)
    once("svc", rows, () => services.replaceChildren(...rows.map((r) => h("tr", {},
      h("th", { scope: "row", text: r.label }),
      h("td", {}, pill(r.chip)),
      h("td", { class: "muted", text: r.text || "–" })))));
  }

  function attentionItems() {
    if (!health) return [];
    const items = [];
    for (const r of health.container || []) {
      if (r.level !== "warn" && r.level !== "bad") continue;
      for (const t of r.reasons || []) items.push({ level: r.level, text: t, help: SERVICE_HELP[r.key] || "", link: ["#/logs", "Open logs"] });
    }
    const byFile = Object.fromEntries((camList?.cameras || []).map((c) => [c.settings, c]));
    for (const c of health.cameras || []) {
      if (!c.running) continue;
      const cam = byFile[c.settings];
      const help = cam && sourceGone(cam) ? GONE_HELP : CAMERA_HELP;
      for (const t of c.reasons || []) {
        items.push({ level: c.level === "bad" ? "bad" : "warn", text: `${c.name}: ${t}`, help,
          link: [`#/camera/${encodeURIComponent(c.settings)}`, `Open ${c.name}`] });
      }
    }
    return items;
  }

  // Only when something needs action (DESIGN.md rule 3): what happened, what to do, and the link for it.
  function drawAttention() {
    const items = health ? attentionItems() : [];
    attentionBox.hidden = !items.length;
    once("att", items, () => attention.replaceChildren(...(!items.length ? []
      : [h("ul", { class: "attlist" }, items.map((it) => h("li", {},
        pill(it.level === "bad" ? { text: "Problem", cls: "bad" } : { text: "Warning", cls: "warn" }),
        h("div", { class: "attbody" }, h("div", { text: it.text }),
          it.help ? h("div", { class: "muted small", text: it.help }) : null),
        h("a", { class: "btn sm", href: it.link[0], text: it.link[1] }))))])));
  }

  function drawModules() {
    if (!modules) {
      once("mod", "none", () => modList.replaceChildren(h("span", { class: "muted", text: "The Bridge did not say which modules it has." })));
      return;
    }
    const rows = modules.map((m) => [m.name, MODULE_STATE[m.state] || { text: m.state, cls: "off" }]);
    once("mod", rows, () => modList.replaceChildren(...(rows.length
      ? rows.map(([name, state]) => h("div", { class: "sumrow" }, h("span", { text: name }), pill(state)))
      : [h("span", { class: "muted", text: "This Bridge has no modules." })])));
  }

  function drawSensors() {
    const link = view.querySelector("[data-sensors-link]");
    if (modules && !moduleOn("sensors")) {
      link.hidden = true;
      once("sen", "off", () => senList.replaceChildren(
        h("p", { class: "muted" }, "The Sensors module is off. Switch it on to use ESPHome devices and alarm triggers. ",
          h("a", { href: "#/modules", text: "Open Modules" }))));
      return;
    }
    link.hidden = false;
    const rows = [];
    if (esp) {
      const devs = esp.devices || [];
      const entities = devs.reduce((n, d) => n + (d.entities || []).length, 0);
      rows.push(["ESPHome devices", esp.error ? esp.error
        : devs.length ? `${devs.filter((d) => d.state === "connected").length} of ${devs.length} connected · ${plural(entities, "entity", "entities")}` : "None yet"]);
    } else rows.push(["ESPHome devices", "–"]);
    if (alarms) {
      const last = Math.max(0, ...(alarms.history || []).filter((x) => x.trigger !== "test").map((x) => x.time || 0));
      rows.push(["Alarm webhooks", `${plural((alarms.rules || []).length, "rule")} · last sent ${last ? `${fmtAge(Date.now() / 1000 - last)} ago` : "never"}`]);
    } else rows.push(["Alarm webhooks", "–"]);
    once("sen", rows, () => senList.replaceChildren(...rows.map(([k, v]) =>
      h("div", { class: "sumrow" }, h("span", { text: k }), h("span", { class: "muted", text: v })))));
  }

  function drawFooter() {
    footVersion.textContent = [`UniFi Bridge${sys?.version ? ` v${sys.version}` : ""}`,
      sys?.testedProtect ? `tested with Protect ${sys.testedProtect}` : null, "not affiliated with Ubiquiti"].filter(Boolean).join(" · ");
  }

  function drawAll() {
    drawOverall(); drawServices(); drawCameras(); drawModules(); drawSensors(); drawAttention(); drawFooter(); tick();
  }

  async function load() {
    const [hRes, cRes] = await Promise.allSettled([api("/api/bridge/health"), api("/api/cameras")]);
    if (!checked.isConnected) return; // another page is open by now
    if (cRes.status === "fulfilled") { camList = cRes.value; drawProtect(camList.cameras || []); }
    if (hRes.status === "fulfilled") { health = hRes.value; failed = ""; checkedAt = Date.now(); }
    else { health = null; failed = why(hRes.reason); }
    drawAll();
  }

  async function loadSlow() {
    sys = await refreshHeader();
    if (!checked.isConnected) return;
    if (moduleOn("sensors")) {
      const [e, a] = await Promise.allSettled([api("/api/esphome"), api("/api/esphome/alarms")]);
      esp = e.status === "fulfilled" ? e.value : { error: `Could not load: ${why(e.reason)}` };
      alarms = a.status === "fulfilled" ? a.value : null;
    } else { esp = null; alarms = null; }
    if (checked.isConnected) drawAll();
  }

  every(load, STATUS_POLL_MS);
  every(loadSlow, 15000);
  hardware.start();
  timers.push(setInterval(tick, 1000));
}

// ---------- sensors (ESPHome) ----------
// #/sensors: one card per ESPHome device (Web/esphome_bridge.py) with what each entity becomes in Protect
// (docs/sensors-feasibility.md), the Protect alarm triggers with the Protect connection under them, and the recent
// alarm calls (espAlarmUI below). Devices and triggers are polled every 3 s; open forms are never redrawn by a poll.
const ESP_STATE = {
  connected: { text: "Connected", cls: "ok" }, connecting: { text: "Connecting", cls: "warn" },
  disconnected: { text: "Disconnected", cls: "warn" }, error: { text: "Error", cls: "bad" },
};
const ESP_BINARY_WORDS = {
  door: ["Open", "Closed"], window: ["Open", "Closed"], opening: ["Open", "Closed"], garage_door: ["Open", "Closed"],
  motion: ["Detected", "Clear"], occupancy: ["Detected", "Clear"], presence: ["Detected", "Clear"],
  moisture: ["Wet", "Dry"], tamper: ["Tampered", "OK"], smoke: ["Smoke", "Clear"], carbon_monoxide: ["CO", "Clear"],
  battery: ["Low", "Normal"],
};

function espAgo(ts) {
  if (!ts) return "–";
  const s = Math.max(0, Math.round(Date.now() / 1000 - ts));
  return s < 2 ? "just now" : `${fmtAge(s)} ago`;
}

function espValue(e) {
  if (e.value == null) return e.kind === "event" ? "No event yet" : "–";
  if (e.kind === "binary_sensor") {
    const words = ESP_BINARY_WORDS[e.device_class] || ["On", "Off"];
    return e.value ? words[0] : words[1];
  }
  if (e.kind === "event") return `${String(e.value).replace(/_/g, " ")} · ${espAgo(e.updated_at)}`;
  if (typeof e.value === "number") return `${Number.isInteger(e.value) ? e.value : e.value.toFixed(2)}${e.unit ? ` ${e.unit}` : ""}`;
  if (typeof e.value === "boolean") return e.value ? "On" : "Off";
  return String(e.value);
}

function pageHead(title, lead, ...actions) {
  return h("div", { class: "headrow end" },
    h("div", { class: "headtext" }, h("h1", { text: title }), typeof lead === "string" ? h("p", { class: "subline", text: lead }) : lead),
    actions.length ? h("div", { class: "btnrow" }, actions) : null);
}

const SENSORS_LEAD = "ESPHome devices, and the Protect alarms they can set off";

function renderSensorsOff() {
  view.replaceChildren(
    pageHead("Sensors", SENSORS_LEAD),
    h("section", { class: "panel" },
      h("p", { text: "The Sensors module is off. Switch it on to use ESPHome devices and alarm triggers." }),
      h("div", {}, h("a", { class: "btn primary", href: "#/modules" }, "Open Modules"))));
}

// The page itself only opens while the module is on. If the Bridge can't say, the page opens and shows its own errors.
async function openSensors() {
  const loading = h("p", { class: "muted", text: "Loading…" });
  view.replaceChildren(pageHead("Sensors", SENSORS_LEAD), loading);
  await loadModules().catch(() => { /* see above */ });
  if (!loading.isConnected) return; // another page is open by now
  if (modules && !moduleOn("sensors")) renderSensorsOff();
  else renderSensors();
}

function renderSensors() {
  let devices = [];
  const alarmUI = espAlarmUI(() => devices);
  const list = h("div", { class: "stack" }, h("p", { class: "muted", text: "Loading…" }));
  const hostIn = h("input", { type: "text", placeholder: "192.0.2.11 or my-sensor.local", autocomplete: "off", required: true });
  const portIn = h("input", { type: "number", value: "6053", min: "1", max: "65535" });
  const keyIn = h("input", { type: "password", placeholder: "api: encryption: key (base64)", autocomplete: "off", required: true });
  const nameIn = h("input", { type: "text", placeholder: "optional, defaults to the device's name", autocomplete: "off" });
  const status = h("p", { class: "progress" });
  const submit = h("button", { type: "submit", class: "btn primary" }, "Connect and add");
  const form = h("form", { class: "panel formcard", hidden: true, "aria-labelledby": "espadd-h", onsubmit: async (ev) => {
    ev.preventDefault();
    submit.disabled = true; status.className = "progress"; status.textContent = "Connecting to the device…";
    try {
      const dev = await api("/api/esphome/devices", { method: "POST", body: JSON.stringify({
        host: hostIn.value.trim(), port: Number(portIn.value) || 6053, key: keyIn.value.trim(), name: nameIn.value.trim() }) });
      toast(`${dev.name} added`);
      keyIn.value = ""; hostIn.value = ""; nameIn.value = ""; status.textContent = ""; form.hidden = true;
      await load();
    } catch (err) {
      status.className = "err"; status.textContent = err.message;
    } finally {
      submit.disabled = false;
    }
  } },
    h("h2", { id: "espadd-h", text: "Add ESPHome device" }),
    h("p", { class: "muted", text: "The device needs the native API with encryption (api: encryption: key: in its YAML). The key is stored in the Bridge's data folder and never shown again." }),
    h("div", { class: "fields" },
      h("label", { class: "field" }, "Host", hostIn), h("label", { class: "field" }, "Port", portIn),
      h("label", { class: "field" }, "Encryption key", keyIn), h("label", { class: "field" }, "Name", nameIn)),
    h("div", { class: "btnrow formbtns" }, submit,
      h("button", { type: "button", class: "btn", onclick: () => { form.hidden = true; status.textContent = ""; } }, "Cancel"), status));

  view.replaceChildren(
    pageHead("Sensors", SENSORS_LEAD,
      h("button", { type: "button", class: "btn primary", onclick: () => { form.hidden = false; hostIn.focus(); } },
        icon("M12 5v14M5 12h14"), "Add ESPHome device")),
    form, list, alarmUI.card, alarmUI.editor, alarmUI.settingsCard, alarmUI.historyCard);

  async function remove(dev) {
    if (!confirm(`Remove ${dev.name} (${dev.host})? Its key is deleted from the Bridge, and so are its alarm triggers.`)) return;
    try {
      await api(`/api/esphome/devices/${encodeURIComponent(dev.id)}`, { method: "DELETE" });
      toast(`${dev.name} removed`);
      await load();
    } catch (err) {
      toast(`${dev.name}: ${err.message}`, "error");
    }
  }

  function deviceCard(dev, i) {
    const st = ESP_STATE[dev.state] || { text: dev.state, cls: "off" };
    const info = dev.info || {};
    const hid = `esp-${i}-h`;
    const since = dev.state === "connected" && dev.connected_since ? `connected ${fmtAge(Date.now() / 1000 - dev.connected_since)}` : "";
    const rows = (dev.entities || []).map((e) => h("tr", {},
      h("th", { scope: "row" }, e.name, h("span", { class: "sub", text: e.device_class ? `${e.kind} · ${e.device_class}` : e.kind })),
      h("td", { "data-label": "Now", text: espValue(e) }),
      e.mapping
        ? h("td", { "data-label": "As a Protect sensor", text: e.mapping.label })
        : h("td", { class: "muted", "data-label": "As a Protect sensor" }, "No Protect sensor", h("span", { class: "sub", text: e.unmapped || "" })),
      h("td", { class: e.mapping?.event ? "mono" : "muted", "data-label": "Protect event", text: e.mapping?.event || "–" })));
    return h("section", { class: "panel", "aria-labelledby": hid },
      h("div", { class: "cardtop" },
        h("div", { class: "cardtitle" },
          h("div", { class: "titlerow" }, h("h2", { id: hid, text: dev.name }), pill(st)),
          h("span", { class: "small muted" }, h("span", { class: "mono", text: `${dev.host}:${dev.port}` }),
            [info.esphome_version && `ESPHome ${info.esphome_version}`, info.model, "encrypted", since,
              `${dev.mapped || 0} mapped, ${dev.unmapped || 0} not mapped`].filter(Boolean).map((t) => ` · ${t}`).join(""))),
        h("button", { type: "button", class: "btn danger", "aria-label": `Remove ${dev.name}`, onclick: () => remove(dev) }, "Remove")),
      dev.last_error ? h("p", { class: "err wide", text: dev.last_error }) : null,
      rows.length
        ? h("div", { class: "tablewrap" }, h("table", { class: "camtable enttable" },
          h("caption", { class: "sr", text: `${dev.name}: entities and what they become in Protect` }),
          h("thead", {}, h("tr", {},
            h("th", { scope: "col", text: "Entity" }), h("th", { scope: "col", text: "Now" }),
            h("th", { scope: "col", text: "As a Protect sensor" }), h("th", { scope: "col", text: "Protect event" }))),
          h("tbody", {}, rows)))
        : h("p", { class: "empty", text: dev.state === "connected" ? "No entities." : "Entities appear once the device is connected." }));
  }

  async function load() {
    try {
      const res = await api("/api/esphome");
      await alarmUI.refresh();
      devices = res.devices || [];
      if (res.error) list.replaceChildren(h("p", { class: "err wide", text: res.error }));
      else if (!devices.length) {
        form.hidden = false;
        list.replaceChildren(h("section", { class: "emptybox" },
          h("h2", { text: "No ESPHome devices yet" }),
          h("p", { text: "Add one with its address and encryption key. Its entities show here with what each becomes in Protect." })));
      } else {
        // Redraw only on a change, so a poll never takes the focus from the Remove button.
        put(list, devices.map((d) => ({ ...d, entities: (d.entities || []).map((e) => ({ ...e, updated_at: e.kind === "event" ? e.updated_at : 0 })) })),
          () => list.replaceChildren(...devices.map(deviceCard)));
      }
      alarmUI.draw();
    } catch (err) {
      await loadModules().catch(() => { /* the message below says it */ });
      if (!list.isConnected) return; // another page is open by now
      if (modules && !moduleOn("sensors")) { timers.forEach(clearInterval); timers = []; renderSensorsOff(); return; }
      delete list.dataset.drawn;
      list.replaceChildren(h("p", { class: "err wide", text: `Could not load sensors: ${err.message}` }));
    }
  }
  every(load);
}

// ---------- sensors: Protect Alarm Manager webhooks ----------
// An ESPHome state change that matches a trigger calls Protect's integration API
// POST /proxy/protect/integration/v1/alarm-manager/webhook/<Trigger ID>, which runs the alarms in Protect's
// Alarm Manager that start from a "Webhook" trigger with that ID (Web/protect_alarms.py,
// docs/protect-alarm-webhooks.md). The API key is write-only here: the Bridge never sends it back.
const ALARM_KIND = { binary_sensor: "binary", event: "event", sensor: "numeric" };
const ALARM_RESULT = {
  sent: "ok", failed: "bad", dropped: "bad", "not sent": "warn", cooldown: "off", sending: "warn",
};
const testResult = (res) => (res.status === "sent" ? `Sent: Protect answered ${res.http}`
  : `${res.status}${res.http ? ` (HTTP ${res.http})` : ""}${res.error ? `: ${res.error}` : ""}`);

function espAlarmUI(getDevices) {
  let data = { settings: {}, rules: [], history: [] };
  let loaded = false;
  let settingsShown = false;
  const entRef = (e) => e.object_id || `key:${e.key}`;

  // ----- Protect connection (console URL, write-only API key, TLS check); opened from "Change" -----
  const urlIn = h("input", { type: "text", placeholder: "https://192.0.2.1", autocomplete: "off" });
  const keyIn = h("input", { type: "password", autocomplete: "new-password", placeholder: "paste the integration API key" });
  const tlsIn = h("input", { type: "checkbox" });
  const keyState = h("span", { class: "small muted" });
  const setStatus = h("p", { class: "progress" });
  const linkText = h("p", { class: "small muted mono", style: "word-break:break-all" });
  async function saveSettings(body, okMsg) {
    setStatus.className = "progress"; setStatus.textContent = "Saving…";
    try {
      data.settings = await api("/api/esphome/alarms/settings", { method: "PUT", body: JSON.stringify(body) });
      keyIn.value = ""; setStatus.textContent = ""; toast(okMsg);
      settingsCard.hidden = !!(data.settings.console_url && data.settings.key_set);
      drawSettings();
    } catch (err) {
      setStatus.className = "err"; setStatus.textContent = err.message;
    }
  }
  const clearBtn = h("button", { type: "button", class: "btn danger", onclick: () => {
    if (confirm("Remove the stored Protect API key? Triggers stop sending until a new key is saved.")) saveSettings({ clear_key: true }, "API key removed");
  } }, "Remove key");
  const settingsCard = h("form", { class: "panel formcard", hidden: true, "aria-labelledby": "conn-h", onsubmit: (ev) => {
    ev.preventDefault();
    saveSettings({ console_url: urlIn.value.trim(), api_key: keyIn.value.trim(), verify_tls: tlsIn.checked }, "Protect connection saved");
  } },
    h("h2", { id: "conn-h", text: "Protect connection" }),
    h("p", { class: "muted", text: "Create an API key in Protect (Integrations: the plug icon in Protect's left bar). The Bridge uses it only to call alarm webhooks." }),
    h("div", { class: "fields" },
      h("label", { class: "field" }, "Console URL", urlIn),
      h("label", { class: "field" }, h("span", {}, "API key ", keyState), keyIn)),
    h("label", { class: "check" }, tlsIn,
      h("span", {}, "Verify the console's TLS certificate", h("span", { class: "muted small", style: "display:block", text: "Leave off for a UniFi console with its own self-signed certificate." }))),
    linkText,
    h("div", { class: "btnrow formbtns" },
      h("button", { type: "submit", class: "btn primary" }, "Save"), clearBtn,
      h("button", { type: "button", class: "btn", onclick: () => { settingsCard.hidden = true; setStatus.textContent = ""; } }, "Close"), setStatus));
  function openSettings() {
    settingsShown = false; drawSettings();
    settingsCard.hidden = false;
    settingsCard.scrollIntoView({ behavior: "smooth", block: "nearest" });
    urlIn.focus({ preventScroll: true });
  }
  function drawSettings() {
    const s = data.settings || {};
    keyState.textContent = s.key_set ? "(stored, never shown)" : "(not set)";
    keyIn.placeholder = s.key_set ? "leave empty to keep the stored key" : "paste the integration API key";
    clearBtn.hidden = !s.key_set;
    linkText.textContent = s.webhook_base ? `Calls POST ${s.webhook_base}<Trigger ID> with header X-API-KEY` : "";
    if (!settingsShown) { urlIn.value = s.console_url || ""; tlsIn.checked = !!s.verify_tls; settingsShown = true; }
    const ready = !!(s.console_url && s.key_set);
    put(connLine, [s.console_url, s.key_set, s.verify_tls], () => connLine.replaceChildren(
      h("span", {}, "Protect ", s.console_url ? h("span", { class: "mono strong", text: s.console_url }) : h("span", { class: "warntext", text: "not set" })),
      h("span", {}, "API key ", s.key_set ? h("span", { class: "oktext", text: "set" }) : h("span", { class: "warntext", text: "not set" })),
      h("span", { text: s.verify_tls ? "Certificate check on" : "Certificate check off (self-signed console)" }),
      h("button", { type: "button", class: "linkbtn", "aria-label": "Change the Protect connection", onclick: openSettings }, ready ? "Change" : "Set up")));
  }

  // ----- trigger editor (one form; the poll does not redraw it) -----
  const editor = h("form", { class: "panel formcard", hidden: true, "aria-labelledby": "trig-h" });
  const ruleEntity = (r) => {
    const dev = getDevices().find((d) => d.id === r.device_id);
    return { dev, ent: dev && (dev.entities || []).find((e) => entRef(e) === r.entity) };
  };
  function openEditor(rule) {
    const choices = [];
    for (const dev of getDevices()) for (const e of dev.entities || []) if (ALARM_KIND[e.kind]) choices.push({ dev, e });
    let dev = null;
    let e = null;
    if (rule) {
      ({ dev, ent: e } = ruleEntity(rule));
      dev = dev || { id: rule.device_id, name: rule.device_name };
      e = e || { name: rule.entity_name, kind: rule.entity_kind, unit: rule.unit };
    } else if (!choices.length) {
      toast("No sensor can start an alarm yet: add an ESPHome device and wait until it is connected.", "error");
      return;
    }
    const status = h("p", { class: "progress" });
    const entSel = rule ? null : h("select", { required: true }, choices.map((c, i) => h("option", { value: String(i), text: `${c.dev.name} · ${c.e.name}` })));
    const idIn = h("input", { type: "text", value: rule?.webhook_id || "", placeholder: "Trigger ID from the alarm in Protect", autocomplete: "off", required: true });
    const coolIn = h("input", { type: "number", value: String(rule ? rule.cooldown_s : 30), min: "0", max: "86400", step: "1" });
    const enIn = h("input", { type: "checkbox", role: "switch", class: "switch", checked: rule ? rule.enabled !== false : true });
    const condBox = h("div", { class: "fields condfields" });
    let read = () => ({});
    function drawCond() {
      if (entSel) ({ dev, e } = choices[Number(entSel.value)]);
      const kind = ALARM_KIND[e.kind] || rule?.kind;
      const r = rule || { mode: kind === "numeric" ? "above" : kind === "event" ? "event" : "on", event_types: [] };
      if (kind === "binary") {
        const sel = h("select", {}, [["on", "Becomes active (opens, motion, wet, …)"], ["off", "Becomes inactive"], ["both", "Any change"]]
          .map(([v, t]) => h("option", { value: v, text: t, selected: r.mode === v })));
        condBox.replaceChildren(h("label", { class: "field" }, "Fire when", sel));
        read = () => ({ mode: sel.value });
      } else if (kind === "event") {
        const evIn = h("input", { type: "text", value: (r.event_types || []).join(", "), placeholder: "empty = any event, e.g. double_press, long_press", autocomplete: "off" });
        condBox.replaceChildren(h("label", { class: "field" }, "Event types", evIn));
        read = () => ({ event_types: evIn.value });
      } else {
        const sel = h("select", {}, [["above", "Reaches or goes above"], ["below", "Reaches or goes below"]]
          .map(([v, t]) => h("option", { value: v, text: t, selected: r.mode === v })));
        const thIn = h("input", { type: "number", step: "any", value: r.threshold != null ? String(r.threshold) : "", required: true });
        const hyIn = h("input", { type: "number", step: "any", min: "0", value: String(r.hysteresis || 0) });
        condBox.replaceChildren(h("label", { class: "field" }, "Fire when the value", sel), h("label", { class: "field" }, `Threshold${e.unit ? ` (${e.unit})` : ""}`, thIn),
          h("label", { class: "field" }, "Hysteresis (re-arm distance)", hyIn));
        read = () => ({ mode: sel.value, threshold: thIn.value === "" ? null : Number(thIn.value), hysteresis: Number(hyIn.value) || 0 });
      }
    }
    entSel?.addEventListener("change", drawCond);
    drawCond();
    async function act(fn) {
      status.className = "progress"; status.textContent = "Working…";
      try { await fn(); } catch (err) { status.className = "err"; status.textContent = err.message; }
    }
    const body = () => ({ webhook_id: idIn.value.trim(), cooldown_s: Number(coolIn.value) || 0, enabled: enIn.checked, ...read() });
    editor.onsubmit = (ev) => {
      ev.preventDefault();
      act(async () => {
        if (rule) await api(`/api/esphome/alarms/rules/${encodeURIComponent(rule.id)}`, { method: "PUT", body: JSON.stringify(body()) });
        else await api("/api/esphome/alarms/rules", { method: "POST", body: JSON.stringify({ device_id: dev.id, entity: entRef(e), ...body() }) });
        toast(`${e.name}: trigger saved`); editor.hidden = true; await refresh(); draw();
      });
    };
    editor.replaceChildren(
      h("h2", { id: "trig-h", text: rule ? `Edit trigger · ${dev.name} › ${e.name}` : "Add alarm trigger" }),
      h("div", { class: "fields" },
        entSel ? h("label", { class: "field" }, "Sensor", entSel) : null,
        h("label", { class: "field" }, "Protect trigger ID", idIn),
        h("label", { class: "field" }, "Wait between calls (seconds)", coolIn)),
      condBox,
      h("label", { class: "switchrow" }, enIn, "On"),
      h("div", { class: "btnrow formbtns" },
        h("button", { type: "submit", class: "btn primary" }, "Save"),
        rule ? h("button", { type: "button", class: "btn danger", onclick: () => act(async () => {
          if (!confirm(`Delete the trigger ${rule.webhook_id} on ${e.name}?`)) { status.textContent = ""; return; }
          await api(`/api/esphome/alarms/rules/${encodeURIComponent(rule.id)}`, { method: "DELETE" });
          toast(`${e.name}: trigger deleted`); editor.hidden = true; await refresh(); draw();
        }) }, "Delete") : null,
        h("button", { type: "button", class: "btn", onclick: () => { editor.hidden = true; } }, "Cancel"), status));
    editor.hidden = false;
    editor.scrollIntoView({ behavior: "smooth", block: "nearest" });
    (entSel || idIn).focus({ preventScroll: true });
  }

  // ----- the triggers card: one row per trigger, kept between polls so the focus stays on its switch -----
  const tbody = h("tbody");
  const triggerTable = h("div", { class: "tablewrap", hidden: true }, h("table", { class: "camtable trigtable" },
    h("caption", { class: "sr", text: "Alarm triggers" }),
    h("thead", {}, h("tr", {},
      h("th", { scope: "col", text: "When" }), h("th", { scope: "col", text: "Protect trigger ID" }), h("th", { scope: "col", text: "Wait between" }),
      h("th", { scope: "col", text: "On" }), h("th", { scope: "col" }, h("span", { class: "sr", text: "Actions" })))),
    tbody));
  const noTriggers = h("p", { class: "empty", hidden: true, text: "No triggers yet. Make an alarm in Protect with a webhook trigger, then add it here." });
  const connLine = h("div", { class: "connline" });
  const rows = new Map();
  const card = h("section", { class: "panel", "aria-labelledby": "al-h" },
    h("div", { class: "cardtop" },
      h("div", { class: "cardtitle grow" },
        h("h2", { id: "al-h", text: "Alarm triggers" }),
        h("p", { class: "small dim", text: "When a sensor changes, the Bridge calls a Protect alarm's webhook. Make the alarm in Protect with a webhook trigger, then paste its trigger ID here." })),
      h("button", { type: "button", class: "btn", onclick: () => openEditor(null) }, "Add trigger")),
    triggerTable, noTriggers, connLine);

  function triggerRow(id) {
    const when = h("th", { scope: "row" });
    const hookId = h("td", { class: "mono", "data-label": "Protect trigger ID" });
    const wait = h("td", { class: "num", "data-label": "Wait between" });
    const err = h("div", { class: "err" });
    let working = false;
    const input = switchInput("", async (on) => {
      working = true;
      try {
        const r = await api(`/api/esphome/alarms/rules/${encodeURIComponent(id)}`, { method: "PUT", body: JSON.stringify({ enabled: on }) });
        data.rules = data.rules.map((x) => (x.id === id ? r : x));
        err.textContent = "";
        toast(`Trigger ${r.webhook_id} ${r.enabled ? "on" : "off"}`);
      } catch (e) {
        err.textContent = `Could not switch it ${on ? "on" : "off"}: ${why(e)}`;
      }
      working = false;
      draw();
    });
    const testBtn = h("button", { type: "button", class: "btn sm", onclick: async () => {
      const r = data.rules.find((x) => x.id === id);
      testBtn.disabled = true;
      try {
        const res = await api(`/api/esphome/alarms/rules/${encodeURIComponent(id)}/test`, { method: "POST" });
        toast(`${r.webhook_id}: ${testResult(res)}`, res.status === "sent" ? "info" : "error");
        await refresh(); drawHistory();
      } catch (e) {
        toast(`${r.webhook_id}: ${why(e)}`, "error");
      } finally {
        testBtn.disabled = false;
      }
    } }, "Test");
    const editBtn = h("button", { type: "button", class: "btn sm", onclick: () => openEditor(data.rules.find((x) => x.id === id)) }, "Edit");
    const node = h("tr", {}, when, hookId, wait, h("td", { class: "oncell", "data-label": "On" }, input, err),
      h("td", { class: "actionscell" }, h("span", { class: "rowactions" }, testBtn, editBtn)));
    function draw() {
      const r = data.rules.find((x) => x.id === id);
      if (!r) return;
      const { dev, ent } = ruleEntity(r);
      const entName = ent?.name || r.entity_name || r.entity;
      const devName = dev?.name || r.device_name || "";
      put(when, [entName, devName, r.condition], () => when.replaceChildren(`${entName} ${r.condition}`,
        h("span", { class: "sub", text: [devName, entName].filter(Boolean).join(" · ") })));
      hookId.textContent = r.webhook_id;
      wait.textContent = r.cooldown_s ? fmtWait(r.cooldown_s) : "none";
      input.setAttribute("aria-label", `Trigger ${r.webhook_id} on`);
      testBtn.setAttribute("aria-label", `Test trigger ${r.webhook_id}`);
      testBtn.title = "Calls the webhook now, ignoring the condition and the wait";
      editBtn.setAttribute("aria-label", `Edit trigger ${r.webhook_id}`);
      if (!working) input.checked = r.enabled !== false;
    }
    return { node, draw };
  }

  function draw() {
    if (!loaded) return;
    const ids = new Set((data.rules || []).map((r) => r.id));
    for (const [id, row] of rows) if (!ids.has(id)) { row.node.remove(); rows.delete(id); }
    for (const r of data.rules || []) {
      if (!rows.has(r.id)) { rows.set(r.id, triggerRow(r.id)); tbody.append(rows.get(r.id).node); }
      rows.get(r.id).draw();
    }
    triggerTable.hidden = !rows.size;
    noTriggers.hidden = !!rows.size;
    drawSettings();
    drawHistory();
  }

  // ----- recent alarm calls -----
  const histBody = h("div");
  const historyCard = h("section", { class: "panel", "aria-labelledby": "rec-h" },
    h("div", { class: "cardtop" }, h("h2", { id: "rec-h", text: "Recent alarm calls" })), histBody);
  function drawHistory() {
    const list = [...(data.history || [])].sort((a, b) => b.time - a.time);
    put(histBody, list, () => {
      if (!list.length) {
        histBody.replaceChildren(h("p", { class: "dim", text: "None yet. Each call shows here with its time, the sensor and Protect's answer." }));
        return;
      }
      histBody.replaceChildren(h("div", { class: "tablewrap" }, h("table", { class: "camtable histtable" },
        h("caption", { class: "sr", text: "Recent alarm calls, newest first" }),
        h("thead", {}, h("tr", {}, ["Time", "Sensor", "Condition", "Protect trigger ID", "Protect answered", "Tries"].map((t) => h("th", { scope: "col", text: t })))),
        h("tbody", {}, list.map((x) => h("tr", {},
          h("td", { class: "num", text: new Date(x.time * 1000).toLocaleTimeString() }),
          h("th", { scope: "row" }, x.entity, h("span", { class: "sub", text: x.device })),
          h("td", { text: x.trigger === "test" ? "test call" : `${x.condition}${x.value != null ? ` (${x.value})` : ""}` }),
          h("td", { class: "mono", text: x.webhook_id }),
          h("td", {}, pill({ text: x.http ? `${x.status} · ${x.http}` : x.status, cls: ALARM_RESULT[x.status] || "off" }),
            x.error ? h("span", { class: "sub", text: x.error }) : null),
          h("td", { class: "muted num", text: x.attempts ? String(x.attempts) : "–" })))))));
    });
  }

  async function refresh() {
    try {
      data = await api("/api/esphome/alarms");
      data.rules = data.rules || [];
      if (data.error) { setStatus.className = "err"; setStatus.textContent = data.error; }
    } catch (err) {
      setStatus.className = "err"; setStatus.textContent = `Could not load the alarm settings: ${err.message}`;
      return;
    }
    if (!loaded && !(data.settings?.console_url && data.settings?.key_set)) settingsCard.hidden = false;
    loaded = true;
  }

  return { card, settingsCard, editor, historyCard, refresh, draw };
}

// ---------- modules ----------
// #/modules: one card per module (docs/modules.md) with its state, its scope and its switch. Cards are kept between
// polls, so the focus stays on a switch.
const MODULE_STATE = {
  off: { text: "Off", cls: "off" }, running: { text: "Running", cls: "ok" }, error: { text: "Error", cls: "bad" },
};
const MODULE_SCOPE = { bridge: "For the whole Bridge", camera: "Per camera" };
const MODULE_ON_TEXT = {
  sensors: () => h("span", {}, "Add ESPHome devices and alarm triggers on ", h("a", { href: "#/sensors" }, "Sensors"), "."),
  doorbell: () => "Choose which cameras ring on each camera's page. Those cameras reconnect to Protect.",
};

function renderModules() {
  const status = h("p", { class: "muted", text: "Loading…" });
  const list = h("ul", { class: "modlist", "aria-label": "Modules", hidden: true });
  const rows = new Map(); // one card per module, kept between polls so the focus stays on its switch

  view.replaceChildren(
    pageHead("Modules", "Extras on top of the cameras. Each one is off until you switch it on, and your cameras work without them."),
    status, list,
    h("section", { class: "morebox", "aria-labelledby": "more-h" },
      h("h2", { id: "more-h", text: "More modules later" }),
      h("p", { text: "A module adds features to Protect that a plain camera doesn't have. Each one is tested on its own and can be left off." })));

  function moduleRow(id) {
    const hid = `mod-${id}-h`;
    const name = h("h2", { id: hid });
    const scope = h("span", { class: "small muted" });
    const text = h("p", { class: "dim" });
    const hint = h("p", { class: "modhint" });
    const state = h("span", { class: "modstate" });
    const error = h("div", { class: "err wide" });
    let working = null;
    let failed = "";
    const input = switchInput(id, async (on) => {
      const label = findModule(id).name;
      working = on ? "Switching on…" : "Switching off…"; failed = "";
      draw();
      try {
        const m = await switchModule(id, on);
        if (m.state === "error") toast(`${label}: ${m.error || "it did not start"}`, "error");
        else toast(`${label} is ${m.enabled ? "on" : "off"}`);
      } catch (err) {
        failed = `Could not switch ${label} ${on ? "on" : "off"}: ${why(err)}`;
        toast(failed, "error");
      }
      working = null;
      draw();
    });
    function draw() {
      const m = findModule(id);
      if (!m) return;
      name.textContent = m.name;
      scope.textContent = MODULE_SCOPE[m.scope] || "";
      text.textContent = m.description;
      input.setAttribute("aria-label", `${m.name} module`);
      put(hint, [m.enabled], () => hint.replaceChildren(MODULE_ON_TEXT[id]?.() || ""));
      hint.hidden = !m.enabled || m.state === "error" || !MODULE_ON_TEXT[id];
      if (!working) input.checked = m.enabled;
      state.replaceChildren(pill(working ? { text: working, cls: "warn" } : MODULE_STATE[m.state] || { text: m.state, cls: "off" }));
      error.textContent = working ? "" : failed || (m.state === "error" ? m.error || "The module stopped with an error." : "");
    }
    const node = h("li", { class: "modrow", "aria-labelledby": hid },
      h("div", { class: "modtext" },
        h("div", { class: "titlerow" }, name, state, scope),
        text, hint, error),
      h("label", { class: "switchrow" }, input));
    return { node, draw };
  }

  async function load() {
    try {
      await loadModules();
      status.className = "muted";
      status.textContent = modules?.length ? "" : "This Bridge has no modules.";
    } catch (err) {
      status.className = "err wide";
      status.textContent = `Could not load the modules: ${why(err)}`;
    }
    for (const m of modules || []) {
      if (!rows.has(m.id)) { rows.set(m.id, moduleRow(m.id)); list.append(rows.get(m.id).node); }
      rows.get(m.id).draw();
    }
    status.hidden = !status.textContent;
    list.hidden = !rows.size;
  }
  every(load);
}

// ---------- router ----------
// Old links keep working: #/health opens Status, and anything unknown (the removed #/catalogue too) as well.
function route() {
  const hash = location.hash || "#/";
  const cam = cameraRoute(hash);
  // another tab of the camera page that is open: switch in place, so the focus stays on the tab's link
  if (cam && cameraPage?.filename === cam.filename && view.contains(cameraPage.node)) { cameraPage.show(cam.tab); return; }
  cameraPage = null;
  timers.forEach(clearInterval); timers = [];
  document.title = "UniFi Bridge";
  let nav = "status";
  if (cam) { nav = "cameras"; renderCamera(cam.filename, cam.tab); }
  else if (hash === "#/cameras") { nav = "cameras"; document.title = "Cameras · UniFi Bridge"; renderCameras(); }
  else if (hash === "#/add") { nav = "cameras"; document.title = "Add camera · UniFi Bridge"; renderAdd(); }
  else if (hash === "#/logs") { nav = "logs"; document.title = "Logs · UniFi Bridge"; renderLogs(); }
  else if (hash === "#/sensors") { nav = "sensors"; document.title = "Sensors · UniFi Bridge"; openSensors(); }
  else if (hash === "#/modules") { nav = "modules"; document.title = "Modules · UniFi Bridge"; renderModules(); }
  else renderStatus();
  document.querySelectorAll("[data-nav]").forEach((a) => a.setAttribute("aria-current", a.dataset.nav === nav ? "page" : "false"));
  document.body.dataset.page = nav;
  if (nav !== "status") refreshHeader(); // Status keeps the header fresh itself
  view.focus({ preventScroll: true });
}

window.addEventListener("hashchange", route);
setupMode();
route();
