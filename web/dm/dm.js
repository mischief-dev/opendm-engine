/**
 * DOM for the AI DM table served by `bin/srd-web --dm-module <path|fixture>` (#224).
 *
 * Lobby -> per-viewer fog-of-war map (mockup tab 3) -> object action cards and
 * "Engine result, then DM narration" (mockup tab 4) -> a minimal combat bar.
 *
 * The launch token arrives in the URL fragment, is kept in memory and removed
 * from the address bar; every API call sends it as a bearer token. Server
 * text is untrusted and only ever set with textContent.
 *
 * DM swarm seam: the Chronicle panel mounts into
 * `<section id="dm-chronicle" data-owner="dm-swarm">` and subscribes to the
 * `dm:event` CustomEvent on `document`. `detail` is
 * `{ viewer, event_id, mode, events, hooks, narration }`: exactly what this viewer
 * received for one committed intent (or `{..., events: [], hooks }` from the
 * view's recent hooks on load, with the viewer's whole narration so far). The
 * party view sends viewer "table" with nothing in it. This file never writes into that section.
 */

import { narratedObjectEvents } from "./dm-chronicle.js";
import { createCrisisPanel, playPaused } from "./dm-crisis.js";
import { LEGEND, createMap } from "./dm-map.js";
import {
  EXPLORATION_MOVE_FT,
  applyDeltas,
  attackOptions,
  authHeaders,
  choiceModel,
  chooseIntent,
  defaultSeats,
  hookLine,
  lastObjectResult,
  mapFromSnapshot,
  mechanicsLine,
  moveIntent,
  objectIntent,
  parseMoveCommand,
  readToken,
  rejectionLine,
  seatProblems,
  statePill,
  templateLine,
  tileId,
  tileState,
  titleWords,
} from "./dm-model.js";
import { createPoll } from "./dm-poll.js";
import { mountSay } from "./dm-say.js";

const TABLE = "table";
const MAX_LOG = 200;

const token = readToken(location.hash);
if (location.hash) history.replaceState(null, "", location.pathname);

const app = document.getElementById("dm-app");
const status = document.getElementById("dm-status");

const game = {
  lobby: null,
  seats: [],
  viewers: [],
  viewer: null,
  model: null,
  mode: "exploration",
  party: [],
  active: null,
  controls: {},
  roomId: null,
  busy: false,
  log: [],
  selectedObject: null,
  lastResult: null,
  narrated: new Set(), // object results the Chronicle already tells
  openChoice: null,
  director: null,
  eventId: 0, // the last event this viewer was told about (a step may send no map delta)
};

let ui = null;

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === "class") node.className = String(v);
    else if (k === "text") node.textContent = String(v);
    else node.setAttribute(k, v === true ? "" : String(v));
  }
  for (const c of children) if (c != null && c !== "") node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return node;
}

function note(kind, text) {
  status.replaceChildren(text ? el("p", { class: `notice ${kind}`, role: kind === "err" ? "alert" : "status", text }) : "");
}

async function api(method, path, body, { quiet = false } = {}) {
  const headers = authHeaders(token);
  const init = { method, headers, cache: "no-store", credentials: "omit", redirect: "error" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  let res;
  let data;
  try {
    res = await fetch(path, init);
    data = await res.json();
  } catch (err) {
    if (!quiet) note("err", `The local server did not answer. ${err && err.message ? err.message : ""}`);
    return null;
  }
  if (res.status === 401 || res.status === 403) {
    if (quiet) return null;
    if (!token) note("err", "No session token. Open the full URL that bin/srd-web printed (it ends in #token=...).");
    else note("err", `Refused: ${typeof data.error === "string" ? data.error : `HTTP ${res.status}`}`);
    return null;
  }
  return { status: res.status, body: data };
}

function nameOf(id) {
  const p = game.party.find((m) => m.id === id);
  if (p) return p.name;
  const t = game.model && game.model.tokens[id];
  if (t && t.name) return t.name;
  const o = game.model && game.model.objects[id];
  if (o && o.name) return o.name;
  return titleWords(id);
}

// ---------------------------------------------------------------------------
// Lobby
// ---------------------------------------------------------------------------

async function boot() {
  const r = await api("GET", "/api/dm/lobby");
  if (!r) return;
  if (r.status !== 200) return note("err", r.body.error || "Lobby unavailable.");
  game.lobby = r.body;
  document.title = `${r.body.module.title} · AI DM table`;
  if (r.body.started && r.body.seats.length) {
    game.viewers = r.body.seats.map((s) => s.seat_id);
    return enterTable(game.viewers[0]);
  }
  renderLobby();
}

function renderLobby() {
  const lob = game.lobby;
  const { min_party: min, max_party: max } = lob.settings;
  let seats = defaultSeats(lob.prefabs, Math.min(max, Math.max(min, 3)));
  const rows = el("div", { class: "dm-seats" });
  const count = el("select", { id: "dm-seat-count", "aria-label": "Number of seats" });
  for (let n = min; n <= max; n += 1) count.append(el("option", { value: n, text: `${n} seat${n > 1 ? "s" : ""}`, selected: n === seats.length }));
  const errs = el("div", { class: "dm-errs", "aria-live": "polite" });
  const start = el("button", { class: "btn primary", type: "button", text: "Start" });

  function drawRows() {
    rows.replaceChildren();
    seats.forEach((s, i) => {
      const id = el("input", { type: "text", value: s.seat_id, maxlength: 32, "aria-label": `Seat ${i + 1} id`, spellcheck: "false" });
      id.addEventListener("input", () => (seats[i].seat_id = id.value.trim()));
      const pf = el("select", { "aria-label": `Seat ${i + 1} character` });
      for (const p of lob.prefabs) pf.append(el("option", { value: p.id, text: p.name, selected: p.id === s.prefab_id }));
      pf.addEventListener("change", () => (seats[i].prefab_id = pf.value));
      const who = el("select", { "aria-label": `Seat ${i + 1} player` });
      for (const v of ["human", "ai"]) who.append(el("option", { value: v, text: v === "human" ? "Human (this browser)" : "AI player", selected: v === s.seat }));
      who.addEventListener("change", () => (seats[i].seat = who.value));
      rows.append(el("div", { class: "dm-seat" }, [el("span", { class: "dm-seat-n", text: `Seat ${i + 1}` }), id, pf, who]));
    });
  }
  count.addEventListener("change", () => {
    const n = Number(count.value);
    const fresh = defaultSeats(lob.prefabs, n);
    seats = fresh.map((f, i) => seats[i] || f);
    drawRows();
  });
  start.addEventListener("click", async () => {
    const problems = seatProblems(seats, lob.settings, lob.prefabs.map((p) => p.id));
    errs.replaceChildren(...problems.map((p) => el("p", { class: "notice warn", text: p })));
    if (problems.length || game.busy) return;
    game.busy = true;
    start.disabled = true;
    const r = await api("POST", "/api/dm/start", { seats });
    game.busy = false;
    start.disabled = false;
    if (!r) return;
    if (r.status !== 200) return errs.replaceChildren(el("p", { class: "notice err", text: r.body.error || "Could not start." }));
    game.viewers = r.body.viewers;
    enterTable(game.viewers[0]);
  });
  drawRows();
  app.replaceChildren(
    el("section", { class: "card dm-lobby", "aria-labelledby": "dm-lobby-h" }, [
      el("h1", { id: "dm-lobby-h", text: lob.module.title }),
      el("p", { class: "muted", text: `Solo or with AI companions: ${min} to ${max} seats, prefab characters only. Human seats are played from this browser.` }),
      el("label", { class: "dm-row" }, ["Party size ", count]),
      rows,
      errs,
      el("div", { class: "dm-row" }, [start]),
    ]),
  );
}

// ---------------------------------------------------------------------------
// Table
// ---------------------------------------------------------------------------

function buildTable() {
  const banner = el("div", { class: "dm-banner", role: "status", hidden: true });
  const switcher = el("div", { class: "seg", role: "group", "aria-label": "Viewer" });
  const turn = el("p", { class: "dm-turn", "aria-live": "polite" });
  const mapHost = el("div", { class: "dm-map-host" });
  const legend = el("ul", { class: "dm-legend", "aria-label": "Legend" });
  for (const [cls, label] of LEGEND) legend.append(el("li", {}, [el("span", { class: `sw ${cls}`, "aria-hidden": "true" }), label]));
  const tokenKey = el("ul", { class: "dm-legend dm-token-key", "aria-label": "Tokens" });
  const props = el("dl", { class: "dm-props" });
  const mapNote = el("p", { class: "muted dm-map-note", "aria-live": "polite" });
  const cmd = el("input", { type: "text", id: "dm-cmd", placeholder: "move 15 30  or  move to 15,30", "aria-label": "Typed command", spellcheck: "false", maxlength: 40 });
  const go = el("button", { class: "btn", type: "button", text: "Go" });
  const wait = el("button", { class: "btn", type: "button", text: "Wait" });
  const sayHost = el("div", { class: "dm-say" });
  const combatBar = el("div", { class: "dm-combat-bar", hidden: true });
  const crisisCard = el("section", { class: "card dm-crisis", "aria-label": "Party status and crisis", "aria-live": "polite", hidden: true });
  const crisis = createCrisisPanel(crisisCard, { onDecide: sendDecision, onIntent: sendIntent });
  const choiceCard = el("section", { class: "card dm-choice", "aria-labelledby": "dm-choice-h", hidden: true });
  const objCard = el("section", { class: "card dm-obj", "aria-labelledby": "dm-obj-h" });
  const result = el("section", { class: "card dm-result", "aria-labelledby": "dm-result-h" });
  const log = el("ol", { class: "dm-log", "aria-label": "Event log" });

  app.replaceChildren(
    banner,
    el("div", { class: "dm-top" }, [switcher, turn]),
    el("div", { class: "dm-grid" }, [
      el("section", { class: "card dm-fog", "aria-labelledby": "dm-fog-h" }, [
        el("h2", { id: "dm-fog-h", text: "Fog of war" }),
        mapHost,
        mapNote,
        el("div", { class: "dm-row" }, [cmd, go, wait]),
        sayHost,
        combatBar,
        legend,
        tokenKey,
        props,
        el("p", {
          class: "muted",
          text: "Tiles start hidden. Each player receives only a slice from the engine's line of sight. With shared map memory on, explored layout is remembered for the party, without current creature positions. Drag your token, or type a move; the reveal comes from the engine.",
        }),
      ]),
      el("div", { class: "dm-side" }, [
        crisisCard,
        choiceCard,
        objCard,
        result,
        el("section", { class: "card", "aria-labelledby": "dm-log-h" }, [el("h2", { id: "dm-log-h", text: "Event log (placeholder)" }), log]),
      ]),
    ]),
  );
  const map = createMap(mapHost, {
    onMove: (to) => sendIntent(moveIntent(game.viewer, to)),
    onObject: (o) => {
      game.selectedObject = o.id;
      renderObjectCard();
    },
    onNote: (t) => (mapNote.textContent = t),
  });
  go.addEventListener("click", () => runCommand());
  cmd.addEventListener("keydown", (e) => {
    if (e.key === "Enter") runCommand();
  });
  wait.addEventListener("click", () => sendIntent({ type: game.mode === "combat" ? "end_turn" : "wait", actor_id: game.viewer }));
  const say = mountSay(sayHost, { getContext: sayContext, api, send: sendIntent });
  ui = { say, banner, switcher, turn, map, mapNote, cmd, go, wait, combatBar, tokenKey, props, crisis, choiceCard, objCard, result, log };
}

function sayContext() {
  const { viewer, openChoice, eventId, model, busy } = game;
  // A decision or run outcome may add no event, so pausing has to change the context by itself.
  const mode = playPaused(game.director) ? "paused" : game.mode;
  return { viewer, mode, openChoice, eventId, objects: model ? model.objects : {}, busy, canSay: viewer !== TABLE && game.active === viewer && mode === "exploration" };
}

function runCommand() {
  const text = ui.cmd.value;
  const p = parseMoveCommand(text);
  if (!p.ok) {
    ui.mapNote.textContent = p.error;
    return;
  }
  ui.cmd.value = "";
  sendIntent(moveIntent(game.viewer, p.to));
}

async function enterTable(viewer) {
  if (!ui) buildTable();
  await loadViewer(viewer);
}

async function loadViewer(viewer) {
  const isTable = viewer === TABLE;
  const r = await api("GET", isTable ? "/api/dm/table" : `/api/dm/view?viewer=${encodeURIComponent(viewer)}`);
  if (!r) return;
  if (r.status !== 200) return note("err", r.body.error || "View unavailable.");
  note("", "");
  game.viewer = viewer;
  game.viewers = r.body.viewers || game.viewers;
  const v = isTable ? r.body.table : r.body.view;
  game.model = mapFromSnapshot(v.map);
  game.mode = v.mode;
  game.eventId = v.event_id;
  game.party = v.party || [];
  game.director = r.body.director ?? null; // absent on the party view and with the DM stub
  if (!isTable) {
    game.active = v.active_actor_id ?? null;
    game.controls = r.body.controls || {};
    game.roomId = v.room_id ?? null;
    game.openChoice = v.open_choice ?? null;
    const recent = v.hooks || [];
    const res = lastObjectResult(recent);
    if (res && !game.lastResult) game.lastResult = { kind: "result", data: res };
    if (!game.log.length) for (const h of recent) pushLog(hookLine(h, nameOf));
    emit({ viewer, event_id: v.event_id, mode: v.mode, events: [], hooks: recent, narration: r.body.narration || [] });
  } else {
    emit({ viewer, event_id: v.event_id, mode: v.mode, events: [], hooks: [], narration: [] });
  }
  poll.watch(isTable ? null : viewer, r.body.narration_rev);
  renderAll();
}

// Model narration (#253). It only passes narration on: no render, so nothing being typed or confirmed is touched.
const poll = createPoll({
  fetchView: async (viewer) => {
    const r = await api("GET", `/api/dm/view?viewer=${encodeURIComponent(viewer)}`, undefined, { quiet: true });
    return r && r.status === 200 ? r.body : null;
  },
  getEventId: () => game.eventId,
  apply: (viewer, narration) => {
    if (viewer === game.viewer) emit({ viewer, event_id: game.eventId, mode: game.mode, events: [], hooks: [], narration });
  },
});

function emit(detail) {
  for (const id of narratedObjectEvents(detail.narration)) game.narrated.add(id);
  document.dispatchEvent(new CustomEvent("dm:event", { detail }));
}

function pushLog(line) {
  game.log.push(line);
  if (game.log.length > MAX_LOG) game.log.splice(0, game.log.length - MAX_LOG);
}

function sendIntent(intent) {
  return post("/api/dm/intent", { intent });
}

function sendDecision(decisionId, option) {
  return post("/api/dm/decision", { decision_id: decisionId, option });
}

async function post(path, fields) {
  if (game.busy || game.viewer === TABLE) return;
  game.busy = true;
  setBusy(true);
  const viewer = game.viewer;
  const r = await api("POST", path, { viewer, ...fields });
  game.busy = false;
  setBusy(false);
  if (!r) return;
  const b = r.body;
  if (r.status === 422) {
    if (b.rejection) game.lastResult = { kind: "rejection", data: b.rejection };
    ui.mapNote.textContent = b.error || "Refused.";
    pushLog(`refused: ${b.error || ""}`);
    renderAll();
    return;
  }
  if (r.status !== 200) {
    ui.mapNote.textContent = b.error || `HTTP ${r.status}`;
    return;
  }
  const applied = applyDeltas(game.model, b.deltas || []);
  game.model = applied.model;
  game.mode = b.mode;
  game.eventId = b.event_id;
  game.party = b.party || game.party;
  game.active = b.active_actor_id ?? null;
  game.controls = b.controls || {};
  game.openChoice = b.open_choice ?? null;
  game.director = b.director ?? null;
  const res = lastObjectResult(b.hooks);
  if (res) game.lastResult = { kind: "result", data: res };
  for (const h of b.hooks || []) pushLog(hookLine(h, nameOf));
  emit({ viewer, event_id: b.event_id, mode: b.mode, events: b.events || [], hooks: b.hooks || [], narration: b.narration || [] });
  // Hand the browser to the next human seat it controls, or refresh a stale map.
  if (game.active && game.active !== viewer && game.viewers.includes(game.active)) return loadViewer(game.active);
  if (applied.needsSnapshot) return loadViewer(viewer);
  renderAll();
}

function setBusy(on) {
  for (const b of [ui.go, ui.wait]) b.disabled = on;
}

// ---------------------------------------------------------------------------
// Rendering
// ---------------------------------------------------------------------------

function renderAll() {
  renderSwitcher();
  renderTurn();
  const combat = game.mode === "combat";
  ui.banner.hidden = !combat && game.mode !== "ended";
  ui.banner.className = `dm-banner ${combat ? "combat" : "ended"}`;
  ui.banner.textContent = combat ? `Combat! Round ${game.controls.round ?? "?"}. Initiative order is in force.` : game.mode === "ended" ? "The adventure has ended." : "";
  const colors = {};
  game.party.forEach((p, i) => (colors[p.id] = i % 6));
  const mine = game.viewer !== TABLE && game.active === game.viewer && game.mode !== "ended" && !playPaused(game.director);
  const maxFt = combat ? (game.controls.movement_remaining_ft ?? 30) : EXPLORATION_MOVE_FT;
  ui.map.render(game.model, { selfId: game.viewer === TABLE ? null : game.viewer, canMove: mine, maxFt, colors });
  ui.cmd.disabled = !mine;
  ui.wait.disabled = !mine;
  ui.go.disabled = !mine;
  ui.wait.textContent = combat ? "End turn" : "Wait";
  renderTokenKey(colors);
  renderProps();
  renderCombatBar(mine);
  ui.crisis(game.director, nameOf);
  renderChoice(mine);
  ui.say.refresh();
  renderObjectCard();
  renderResult();
  ui.log.replaceChildren(...game.log.slice(-40).map((l) => el("li", { text: l })));
}

function renderSwitcher() {
  const btns = game.viewers.map((v) => {
    const b = el("button", { type: "button", class: "seg-btn", "aria-pressed": String(v === game.viewer), text: nameOf(v) });
    b.addEventListener("click", () => loadViewer(v));
    return b;
  });
  const t = el("button", { type: "button", class: "seg-btn", "aria-pressed": String(game.viewer === TABLE), text: "Party view" });
  t.addEventListener("click", () => loadViewer(TABLE));
  ui.switcher.replaceChildren(...btns, t);
}

function renderTurn() {
  if (game.mode === "ended" || game.director?.outcome) ui.turn.textContent = "Session over.";
  else if (game.director?.decision) ui.turn.textContent = "Play is paused for a decision.";
  else if (game.viewer === TABLE) ui.turn.textContent = "Party view: the union of what the party sees. Read-only.";
  else if (game.active === game.viewer) ui.turn.textContent = `Your turn: ${nameOf(game.viewer)}.`;
  else ui.turn.textContent = `Waiting for ${game.active ? nameOf(game.active) : "the table"}.`;
}

function renderTokenKey(colors) {
  const items = Object.values(game.model.tokens).map((t) =>
    el("li", {}, [el("span", { class: `sw tok-sw ${t.side === "party" ? `tok-${colors[t.id] ?? 0}` : `tok-${t.side}`}`, "aria-hidden": "true" }), `${t.name || t.id}${t.side === "party" && t.hp != null ? ` ${t.hp}/${t.hp_max}` : t.hp_band ? ` (${t.hp_band})` : ""}`]),
  );
  ui.tokenKey.replaceChildren(...items);
}

function renderProps() {
  const m = game.model;
  const counts = { visible: 0, remembered: 0 };
  for (const st of Object.values(m.vis)) counts[st] += 1;
  const rows = [
    ["Viewer", game.viewer === TABLE ? "Table / stream - party union" : `${nameOf(game.viewer)}${game.roomId ? ` (${titleWords(game.roomId)})` : ""}`],
    ["Tiles", `${counts.visible} visible, ${counts.remembered} remembered`],
    ["Room status", game.viewer !== TABLE && game.roomId ? "Entered, revealed in line of sight" : "Unexplored rooms stay black"],
    ["Shared memory", "On (module default)"],
    ["Event", `#${m.eventId}`],
  ];
  ui.props.replaceChildren(...rows.flatMap(([k, v]) => [el("dt", { text: k }), el("dd", { text: v })]));
}

function renderCombatBar(mine) {
  const combat = game.mode === "combat";
  ui.combatBar.hidden = !combat;
  if (!combat) return ui.combatBar.replaceChildren();
  const targets = el("select", { "aria-label": "Target" });
  const weapons = el("select", { "aria-label": "Weapon" });
  for (const w of game.controls.weapons || []) weapons.append(el("option", { value: w.slug, text: w.name }));
  const attack = el("button", { class: "btn primary", type: "button", text: "Attack" });
  const why = el("span", { class: "muted", "aria-live": "polite" });
  const offer = (wanted) => {
    const o = attackOptions(game.model, game.controls.weapons, wanted);
    if (o.weapon) weapons.value = o.weapon;
    targets.replaceChildren(...o.targets.map((t) => el("option", { value: t.id, text: `${t.name || t.id}${t.hp_band ? ` (${t.hp_band})` : ""}` })));
    targets.disabled = !o.targets.length;
    attack.disabled = !mine || !o.targets.length;
    why.textContent = o.note;
  };
  offer(null);
  weapons.addEventListener("change", () => offer(weapons.value));
  attack.addEventListener("click", () => {
    const intent = { type: "attack", actor_id: game.viewer, target_id: targets.value };
    if (weapons.value) intent.weapon = weapons.value;
    sendIntent(intent);
  });
  ui.combatBar.replaceChildren(
    el("span", { class: "muted", text: `Move left: ${game.controls.movement_remaining_ft ?? "?"} ft` }),
    targets,
    weapons,
    attack,
    why,
  );
}

function renderChoice(mine) {
  // Choice prompt and option labels are player-facing module text (the one allowed exception).
  const c = game.viewer === TABLE ? null : choiceModel(game.openChoice, game.viewer);
  ui.choiceCard.hidden = !c;
  if (!c) return ui.choiceCard.replaceChildren();
  const row = el("div", { class: "dm-row" });
  for (const o of c.options) {
    const b = el("button", { class: "btn", type: "button", text: o.label, disabled: !mine || !c.canAnswer });
    b.addEventListener("click", () => sendIntent(chooseIntent(game.viewer, c.id, o.id)));
    row.append(b);
  }
  ui.choiceCard.replaceChildren(
    el("h2", { id: "dm-choice-h", text: "A choice" }),
    el("p", { class: "dm-narration", text: c.prompt }),
    row,
    c.canAnswer ? (mine ? "" : el("p", { class: "muted", text: "Answer on your turn." })) : el("p", { class: "muted", text: "Another seat makes this choice." }),
  );
}

function renderObjectCard() {
  const o = game.selectedObject && game.model.objects[game.selectedObject];
  if (!o) {
    ui.objCard.replaceChildren(el("h2", { id: "dm-obj-h", text: "Objects" }), el("p", { class: "muted", text: "Click a visible door, lever or chest on the map." }));
    return;
  }
  const inView = tileState(game.model, tileId(o.pos)) === "visible";
  const pill = statePill(o.state);
  const mine = game.viewer !== TABLE && game.active === game.viewer && game.mode === "exploration" && !playPaused(game.director);
  const actions = el("div", { class: "dm-row" });
  for (const a of o.actions || []) {
    const b = el("button", { class: "btn", type: "button", text: titleWords(a), disabled: !mine || !inView });
    b.addEventListener("click", () => sendIntent(objectIntent(game.viewer, o.id, a)));
    actions.append(b);
  }
  if (!(o.actions || []).length) actions.append(el("span", { class: "muted", text: "Nothing to do with it now." }));
  ui.objCard.replaceChildren(
    el("h2", { id: "dm-obj-h", text: o.name }),
    el("div", { class: "dm-art", "aria-hidden": "true", text: titleWords(o.kind) }),
    el("dl", { class: "dm-props" }, [
      el("dt", { text: "Object" }),
      el("dd", { text: o.id }),
      el("dt", { text: "State" }),
      el("dd", {}, [el("span", { class: `pill tone-${pill.tone}`, text: pill.label })]),
      el("dt", { text: "Position" }),
      el("dd", { text: `(${o.pos.x},${o.pos.y})${inView ? "" : ", last seen"}` }),
    ]),
    actions,
    el("p", { class: "muted", text: "The engine checks reach, state and cost, then rolls. Checks and DCs show only after it resolves." }),
  );
}

function renderResult() {
  const lr = game.lastResult;
  const kids = [el("h2", { id: "dm-result-h", text: "Engine result, then DM narration" })];
  if (!lr) {
    kids.push(el("dl", { class: "dm-props" }, [el("dt", { text: "Last action" }), el("dd", { text: "None yet" })]));
    ui.result.replaceChildren(...kids);
    return;
  }
  const isRej = lr.kind === "rejection";
  const d = lr.data;
  kids.push(
    el("dl", { class: "dm-props" }, [
      el("dt", { text: "Last action" }),
      el("dd", { text: isRej ? rejectionLine(d) : `${nameOf(d.actor_id)}: ${titleWords(d.action)} ${nameOf(d.object_id)}` }),
      el("dt", { text: "Mechanics" }),
      el("dd", { text: isRej ? "No roll. State unchanged." : mechanicsLine(d) }),
    ]),
    !isRej && game.viewer !== TABLE && game.narrated.has(d.event_id)
      ? el("p", { class: "muted", text: "Narrated in the Chronicle." })
      : el("p", { class: "dm-narration", text: isRej ? d.detail || "" : templateLine(d, nameOf) }),
    el("details", {}, [el("summary", { text: isRej ? "Raw ObjectRejection" : "Raw ObjectResult" }), el("pre", { class: "dm-json", text: JSON.stringify(d, null, 2) })]),
  );
  ui.result.replaceChildren(...kids);
}

boot();
