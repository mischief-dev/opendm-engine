/**
 * DOM for `#/replay`. Parsing, validation, reconstruction, and stepping live
 * in replay-model.js and replay-player.js so they can be tested in Node.
 *
 * Trace text is untrusted (it includes LLM-written table talk). It reaches
 * the page only through textContent, attribute values set with
 * setAttribute, and SVG geometry numbers, never as parsed HTML.
 */

import { createBoard, el, logLine, notice, paintBoard, paintRoster, terrainLegendItems } from "./board-view.js";
import { MAX_LOCAL_BYTES, boardBounds, buildReplay, formatPartySeats, parseTraceText, validateReplayIndex } from "./replay-model.js";
import {
  PLAY_INTERVAL_MS,
  dungeonStepLabel,
  initialDungeonPlayer,
  initialPlayer,
  keyCommand,
  reduceDungeonPlayer,
  reducePlayer,
  stepLabel,
  turnStarts,
} from "./replay-player.js";
import { replayHash } from "./router.js";

const REPO_BLOB = "https://github.com/mischief-dev/opendm-engine/blob/main/";

/** @type {{ controller: AbortController, timer: number } | null} */
let session = null;

/** Stop playback and drop listeners. app.js calls this on every route change. */
export function disposeReplay() {
  if (!session) return;
  session.controller.abort();
  window.clearInterval(session.timer);
  session = null;
}

/**
 * Validate and mount one in-memory trace (schema_version "4" single encounter
 * or schema_version "5" multi-room dungeon) directly into `container`.
 * Used by `bin/srd-web` when opening a finished match in `#/replay`.
 * @param {HTMLElement} container
 * @param {unknown} trace
 * @param {{ name?: string }} [opts]
 * @returns {{ ok: boolean, errors: string[], replay: object | null, dispose: () => void }}
 */
export function mountReplayTrace(container, trace, opts = {}) {
  const result = buildReplay(trace);
  if (!result.ok) {
    container.replaceChildren(notice("err", "This trace can’t be replayed, so nothing is shown.", result.errors));
    return { ok: false, errors: result.errors, replay: null, dispose() {} };
  }
  const me = { controller: new AbortController(), timer: 0 };
  const source = { kind: "local", name: typeof opts.name === "string" && opts.name ? opts.name : "Finished match" };
  const player = mountViewer(container, result.replay, source, me, me.controller.signal, 0);
  return {
    ok: true,
    errors: [],
    replay: result.replay,
    dispose() {
      window.clearInterval(me.timer);
      me.timer = 0;
      me.controller.abort();
      if (player) player.dispose();
    },
  };
}

/**
 * @param {HTMLElement} container
 * @param {{ routeId: string, step?: number, indexUrl: URL, setHash: (hash: string) => void, replaceHash: (hash: string) => void }} ctx
 */
export async function renderReplay(container, ctx) {
  disposeReplay();
  const me = { controller: new AbortController(), timer: 0 };
  session = me;
  const signal = me.controller.signal;
  const stale = () => session !== me;
  let loadSerial = 0;

  const head = el("div", { class: "insp-head" });
  const titles = el("div");
  const crumbs = el("div", { class: "crumbs" });
  crumbs.append(el("a", { href: "#/", text: "Explorer" }), " › Replay");
  titles.append(
    crumbs,
    el("h1", { text: "Arena replay" }),
    el("p", { class: "g-status", text: "Step through a recorded arena combat. Everything runs in this page; local files never leave your browser." }),
  );
  head.append(titles);

  const loader = el("div", { class: "panel pad rp-load" });
  const pickLabel = el("label", { for: "rp-pick", text: "Built-in replay" });
  const pick = el("select", { id: "rp-pick", class: "sel" });
  pick.append(el("option", { value: "", text: "Loading…" }));
  pick.disabled = true;
  const file = el("input", { id: "rp-file", type: "file", accept: ".json,application/json", class: "sr-only" });
  const fileBtn = el("label", { for: "rp-file", class: "btn", text: "Open a trace file" });
  const drop = el("p", { class: "hint", text: "…or drop a .trace.json file here. It is read in this page and never uploaded." });
  loader.append(el("div", { class: "rp-row" }, [pickLabel, pick, fileBtn, file]), drop);

  const status = el("div", { class: "rp-status" });
  const stage = el("div", { class: "rp-stage" });
  const root = el("section", { class: "replay" });
  root.append(head, loader, status, stage);
  container.replaceChildren(root);

  /** @type {Map<string, object>} */
  const rows = new Map();
  let player = null;

  function stopPlayer() {
    window.clearInterval(me.timer);
    me.timer = 0;
    if (player) player.dispose();
    player = null;
  }

  function fail(lead, errors) {
    stopPlayer();
    stage.replaceChildren();
    status.replaceChildren(notice("err", lead, errors));
  }

  function info(lead, detail) {
    status.replaceChildren(notice("info", lead, detail ? [detail] : []));
  }

  function accept(result, source) {
    if (!result.ok) {
      fail("This trace can’t be replayed, so nothing is shown.", result.errors);
      return;
    }
    stopPlayer();
    status.replaceChildren();
    player = mountViewer(stage, result.replay, source, me, signal, source.kind === "built-in" ? ctx.step : 0);
    ctx.step = 0;
    document.title = `Replay · ${result.replay.meta.scenarioName} · OpenDM Rules Engine`;
  }

  async function loadBuiltIn(row) {
    const serial = ++loadSerial;
    stopPlayer();
    stage.replaceChildren();
    info(`Loading ${row.id}…`);
    let result;
    try {
      const res = await fetch(new URL(row.file, ctx.indexUrl), { signal });
      if (!res.ok) throw new Error(`HTTP ${res.status} for ${row.file}`);
      const bytes = new Uint8Array(await res.arrayBuffer());
      if (bytes.byteLength !== row.bytes) throw new Error(`${row.file} is ${bytes.byteLength} bytes; the index says ${row.bytes}.`);
      const hash = await sha256Hex(bytes);
      if (hash !== null && hash !== row.sha256) throw new Error(`${row.file} does not match the SHA-256 in the index.`);
      const text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
      const parsed = parseTraceText(text);
      result = parsed.ok ? buildReplay(parsed.trace) : parsed;
      if (result.ok && result.replay.meta.digest !== row.digest) {
        result = { ok: false, errors: ["The trace digest does not match the replay index."], replay: null };
      }
    } catch (err) {
      if (signal.aborted) return;
      result = { ok: false, errors: [err && err.message ? err.message : "The trace could not be loaded."], replay: null };
    }
    if (stale() || serial !== loadSerial) return;
    accept(result, { kind: "built-in", row });
  }

  function loadLocal(blob) {
    if (!blob) return;
    const serial = ++loadSerial;
    if (ctx.routeId) {
      ctx.replaceHash(replayHash(""));
      ctx.routeId = "";
    }
    pick.value = "";
    if (blob.size > MAX_LOCAL_BYTES) {
      fail("This file is too large to replay.", [`${blob.size} bytes; the limit is ${MAX_LOCAL_BYTES} bytes.`]);
      return;
    }
    stopPlayer();
    stage.replaceChildren();
    info(`Reading ${blob.name}…`);
    const reader = new FileReader();
    reader.addEventListener("load", () => {
      if (stale() || serial !== loadSerial) return;
      const parsed = parseTraceText(typeof reader.result === "string" ? reader.result : null);
      accept(parsed.ok ? buildReplay(parsed.trace) : parsed, { kind: "local", name: blob.name });
    });
    reader.addEventListener("error", () => {
      if (stale() || serial !== loadSerial) return;
      fail("This file could not be read.", []);
    });
    reader.readAsText(blob);
  }

  file.addEventListener("change", () => {
    loadLocal(file.files && file.files[0]);
    file.value = "";
  }, { signal });
  loader.addEventListener("dragover", (event) => {
    event.preventDefault();
    loader.classList.add("drag");
  }, { signal });
  loader.addEventListener("dragleave", () => loader.classList.remove("drag"), { signal });
  loader.addEventListener("drop", (event) => {
    event.preventDefault();
    loader.classList.remove("drag");
    const files = event.dataTransfer && event.dataTransfer.files;
    loadLocal(files && files[0]);
  }, { signal });
  pick.addEventListener("change", () => ctx.setHash(replayHash(pick.value)), { signal });

  let indexErrors = [];
  try {
    const res = await fetch(ctx.indexUrl, { signal });
    if (!res.ok) throw new Error(`replays/index.json HTTP ${res.status}`);
    const checked = validateReplayIndex(await res.json());
    if (checked.ok) for (const row of checked.rows) rows.set(row.id, row);
    else indexErrors = checked.errors;
  } catch (err) {
    if (signal.aborted) return;
    indexErrors = [err && err.message ? err.message : "The replay index could not be loaded."];
  }
  if (stale()) return;

  pick.replaceChildren(el("option", { value: "", text: rows.size ? "Choose a replay…" : "No built-in replays" }));
  for (const row of rows.values()) {
    const opt = el("option", { value: row.id, text: `${row.scenario_name} · seed ${row.seed} · ${row.winner} wins · ${row.id}` });
    if (row.id === ctx.routeId) opt.selected = true;
    pick.append(opt);
  }
  pick.disabled = rows.size === 0;

  if (indexErrors.length) {
    status.replaceChildren(notice("warn", "The built-in replay list isn’t available. You can still open a local trace file.", indexErrors));
  }
  if (ctx.routeId) {
    const row = rows.get(ctx.routeId);
    if (row) await loadBuiltIn(row);
    else if (!indexErrors.length) fail("There is no built-in replay with that id.", [ctx.routeId]);
  } else if (!indexErrors.length) {
    info("Choose a built-in replay or open a local trace file.", "Keys: ← → step, Shift+← → jump a turn, Home/End, Space to play or pause.");
  }
}

/**
 * @param {Uint8Array} bytes
 * @returns {Promise<string | null>} null when Web Crypto is unavailable (insecure context)
 */
async function sha256Hex(bytes) {
  const subtle = globalThis.crypto && globalThis.crypto.subtle;
  if (!subtle) return null;
  const digest = new Uint8Array(await subtle.digest("SHA-256", bytes));
  return [...digest].map((b) => b.toString(16).padStart(2, "0")).join("");
}

/**
 * Build the viewer for one validated replay (single encounter or multi-room dungeon).
 * @returns {{ dispose: () => void }}
 */
function mountViewer(stage, replay, source, me, signal, startAt) {
  if (replay.kind === "dungeon") return mountDungeonViewer(stage, replay, source, me, signal);
  const roster = new Map(replay.roster.map((r) => [r.id, r]));
  const turns = turnStarts(replay.steps);
  let state = reducePlayer(initialPlayer(replay.frames.length), { type: "seek", value: startAt || 0 });
  const local = new AbortController();
  const both = { signal: anySignal(signal, local.signal) };

  const badges = summaryBadges(replay, source);

  const controls = el("div", { class: "rp-ctl", role: "group", "aria-label": "Playback" });
  const btn = (label, aria, cmd) => {
    const b = el("button", { type: "button", class: "btn", text: label, "aria-label": aria });
    b.addEventListener("click", () => dispatch({ type: cmd }), both);
    return b;
  };
  const first = btn("« First", "First step", "first");
  const prev = btn("‹ Prev", "Previous step", "prev");
  const play = btn("Play", "Play", "toggle");
  play.classList.add("primary");
  play.setAttribute("aria-pressed", "false");
  const next = btn("Next ›", "Next step", "next");
  const last = btn("Last »", "Last step", "last");
  const slider = el("input", { type: "range", min: "0", max: String(replay.frames.length - 1), step: "1", value: "0", "aria-label": "Step" });
  slider.addEventListener("input", () => dispatch({ type: "seek", value: Number(slider.value) }), both);
  const pos = el("span", { class: "rp-pos" });
  controls.append(first, prev, play, next, last, el("div", { class: "rp-scrub" }, [slider, pos]));

  const b = boardBounds(replay.frames, replay.bounds, replay.terrain);
  const { svg, layer } = createBoard(b, { bounds: replay.bounds, terrain: replay.terrain });
  const board = el("div", { class: "g-canvas" }, [svg]);
  const legend = el("p", { class: "legend" });
  legend.append(
    el("span", {}, [el("i", { class: "rp-sw-party" }), " Party"]),
    el("span", {}, [el("i", { class: "rp-sw-enemy" }), " Enemies"]),
    ...terrainLegendItems(replay.bounds, replay.terrain),
    el("span", { text: "Dashed square: shared square (count shown)" }),
    el("span", { text: "Gold outline: active turn" }),
  );
  const rosterBox = el("div", { class: "rp-roster" });
  const left = el("div", { class: "rp-left" }, [controls, board, legend, rosterBox]);

  const log = el("ol", { class: "rp-log panel", "aria-label": "Combat log" });
  const items = [];
  const start = el("li", { class: "rp-step" });
  start.append(el("div", { class: "rp-sh", text: `Start · initiative order: ${replay.meta.turnOrder.map((id) => roster.get(id).name).join(", ")}` }));
  for (const note of replay.unattached) start.append(logLine(note));
  log.append(start);
  items.push(start);
  for (const step of replay.steps) {
    const li = el("li", { class: "rp-step" });
    const jump = el("button", { type: "button", class: "rp-sh" });
    jump.append(
      el("b", { text: `#${step.index}` }),
      ` R${step.round} · `,
      el("span", { class: `rp-who side-${step.side === "enemy" ? "enemy" : "party"}`, text: step.actorName }),
      ` · ${step.intent || "action"}`,
    );
    if (step.driver) jump.append(el("span", { class: "idc", text: ` ${step.driver}` }));
    jump.addEventListener("click", () => dispatch({ type: "seek", value: step.index }), both);
    li.append(jump);
    for (const line of step.lines) li.append(logLine(line));
    if (step.rationale) {
      const why = el("details", { class: "rp-why" });
      why.append(el("summary", { text: "Rationale" }), el("p", { text: step.rationale }));
      li.append(why);
    }
    log.append(li);
    items.push(li);
  }
  const right = el("div", { class: "rp-right" }, [el("h2", { class: "sec-h", text: "Combat log" }), log]);
  stage.replaceChildren(badges, el("div", { class: "rp-main" }, [left, right]));

  document.addEventListener("keydown", (event) => {
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    const target = event.target;
    const tag = target && target.tagName;
    if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA" || (target && target.isContentEditable)) return;
    if (event.key === " " && (tag === "BUTTON" || tag === "SUMMARY" || tag === "A")) return;
    const cmd = keyCommand(event.key, { shiftKey: event.shiftKey });
    if (!cmd) return;
    event.preventDefault();
    dispatch(cmd);
  }, both);

  function dispatch(cmd) {
    const was = state.playing;
    state = reducePlayer(state, cmd, turns);
    if (state.playing && !was) {
      window.clearInterval(me.timer);
      me.timer = window.setInterval(() => dispatch({ type: "tick" }), PLAY_INTERVAL_MS);
    } else if (!state.playing && me.timer) {
      window.clearInterval(me.timer);
      me.timer = 0;
    }
    paint();
  }

  function paint() {
    const i = state.index;
    const frame = replay.frames[i];
    const label = stepLabel(replay, i);
    slider.value = String(i);
    slider.setAttribute("aria-valuetext", label);
    pos.textContent = label;
    play.textContent = state.playing ? "Pause" : "Play";
    play.setAttribute("aria-label", state.playing ? "Pause" : "Play");
    play.setAttribute("aria-pressed", state.playing ? "true" : "false");
    first.disabled = prev.disabled = i === 0;
    next.disabled = last.disabled = i === replay.frames.length - 1;
    paintBoard(layer, frame, i > 0 ? replay.frames[i - 1] : null, roster);
    paintRoster(rosterBox, frame, roster);
    items.forEach((li, n) => {
      li.hidden = n > i;
      li.classList.toggle("on", n === i);
      if (n === i) li.setAttribute("aria-current", "step");
      else li.removeAttribute("aria-current");
    });
    const current = items[i];
    const top = current.offsetTop;
    if (top < log.scrollTop || top + current.offsetHeight > log.scrollTop + log.clientHeight) {
      log.scrollTop = Math.max(0, top + current.offsetHeight - log.clientHeight);
    }
  }

  paint();
  return {
    dispose() {
      local.abort();
    },
  };
}

function anySignal(a, b) {
  const c = new AbortController();
  const stop = () => c.abort();
  if (a.aborted || b.aborted) c.abort();
  a.addEventListener("abort", stop, { once: true });
  b.addEventListener("abort", stop, { once: true });
  return c.signal;
}

function summaryBadges(replay, source) {
  const m = replay.meta;
  const row = el("div", { class: "rp-badges" });
  row.append(el("h2", { text: m.scenarioName }));
  const win = m.winner === "party" || m.winner === "enemy" ? m.winner : "other";
  row.append(
    el("span", { class: `pill rp-win-${win}`, text: `Winner: ${m.winner}` }),
    el("span", { class: "pill", text: `Seed ${m.seed}` }),
    el("span", { class: "pill", text: `${m.rounds} ${m.rounds === 1 ? "round" : "rounds"} · ${replay.steps.length} actions` }),
  );
  const s = m.score;
  if (s.composite !== null) {
    const parts = [
      ["outcome", s.outcome],
      ["legality", s.legality],
      ["tactical", s.tactical],
      ["coordination", s.coordination],
    ].filter(([, v]) => v !== null);
    row.append(el("span", {
      class: "pill full",
      text: `Score ${s.composite}${s.side ? ` (${s.side})` : ""}`,
      title: parts.map(([k, v]) => `${k} ${v}`).join(" · "),
    }));
  }
  if (m.violations) row.append(el("span", { class: "pill omit", text: `${m.violations} rejected ${m.violations === 1 ? "attempt" : "attempts"}` }));
  const digest = el("code", { class: "idc", title: m.digest, text: `digest ${m.digest.slice(0, 12)}…` });
  row.append(digest);
  const facts = el("p", { class: "g-status" });
  const seatNote = formatPartySeats(m.partySeats);
  facts.append(`Party: ${seatNote || m.partyDriver} · Enemies: ${m.enemyDriver} · `);
  if (source.kind === "built-in") {
    facts.append(`Built-in: ${source.row.id}`);
    if (source.row.writeup) {
      facts.append(" · ");
      facts.append(el("a", { href: `${REPO_BLOB}${source.row.writeup}`, text: "Session writeup" }));
    }
  } else {
    facts.append(`Local file: ${source.name}`);
  }
  return el("div", {}, [row, facts]);
}

/**
 * Build the multi-room viewer for a validated schema_version "5" dungeon trace.
 * Steps through every room in order, redrawing each room's bounds and terrain
 * and displaying party carryover / Short Rest summaries between rooms.
 * @returns {{ dispose: () => void }}
 */
function mountDungeonViewer(stage, dungeon, source, me, signal) {
  const roomTurns = dungeon.rooms.map((r) => turnStarts(r.replay.steps));
  let state = initialDungeonPlayer(dungeon.rooms.map((r) => r.replay.frames.length));
  const local = new AbortController();
  const both = { signal: anySignal(signal, local.signal) };

  const badges = dungeonSummaryBadges(dungeon, source);

  const roomBar = el("div", { class: "rp-rooms", role: "group", "aria-label": "Dungeon rooms" });
  const roomBtns = dungeon.rooms.map((room) => {
    const label = `Room ${room.roomNumber}/${room.totalRooms} · ${shortRoomLabel(room.name, dungeon.meta.dungeonName)}`;
    const b = el("button", { type: "button", class: "btn rp-room-btn", text: label });
    b.addEventListener("click", () => dispatch({ type: "selectRoom", value: room.index }), both);
    roomBar.append(b);
    return b;
  });
  const roomHead = el("div", { class: "rp-room-head" });

  const controls = el("div", { class: "rp-ctl", role: "group", "aria-label": "Playback" });
  const btn = (label, aria, cmd) => {
    const b = el("button", { type: "button", class: "btn", text: label, "aria-label": aria });
    b.addEventListener("click", () => dispatch({ type: cmd }), both);
    return b;
  };
  const first = btn("« First", "First step of Room 1", "first");
  const prev = btn("‹ Prev", "Previous step", "prev");
  const play = btn("Play", "Play", "toggle");
  play.classList.add("primary");
  play.setAttribute("aria-pressed", "false");
  const next = btn("Next ›", "Next step", "next");
  const last = btn("Last »", "Last step of final room", "last");
  const slider = el("input", { type: "range", min: "0", max: "0", step: "1", value: "0", "aria-label": "Room step" });
  slider.addEventListener("input", () => dispatch({ type: "seek", value: Number(slider.value) }), both);
  const pos = el("span", { class: "rp-pos" });
  controls.append(first, prev, play, next, last, el("div", { class: "rp-scrub" }, [slider, pos]));

  const board = el("div", { class: "g-canvas" });
  const legend = el("p", { class: "legend" });
  const nextRoomBox = el("div", { class: "rp-next-room" });
  const rosterBox = el("div", { class: "rp-roster" });
  const left = el("div", { class: "rp-left" }, [roomBar, roomHead, controls, board, legend, nextRoomBox, rosterBox]);

  const carryoverBox = el("div", { class: "rp-carry-host" });
  const log = el("ol", { class: "rp-log panel", "aria-label": "Combat log" });
  const right = el("div", { class: "rp-right" }, [carryoverBox, el("h2", { class: "sec-h", text: "Combat log" }), log]);
  stage.replaceChildren(badges, el("div", { class: "rp-main" }, [left, right]));

  let renderedRoom = -1;
  let layer = null;
  let roster = new Map();
  let items = [];

  function mountRoom(roomIndex) {
    renderedRoom = roomIndex;
    const room = dungeon.rooms[roomIndex];
    const r = room.replay;
    roster = new Map(r.roster.map((entry) => [entry.id, entry]));

    const win = r.meta.winner === "party" || r.meta.winner === "enemy" ? r.meta.winner : "other";
    roomHead.replaceChildren(
      el("span", { class: "pill", text: `Room ${room.roomNumber} of ${room.totalRooms}` }),
      el("strong", { text: room.name }),
      el("span", { class: `pill rp-win-${win}`, text: `Winner: ${r.meta.winner}` }),
      el("span", { class: "pill", text: `${r.meta.rounds} ${r.meta.rounds === 1 ? "round" : "rounds"} · ${r.steps.length} actions` }),
    );

    slider.max = String(r.frames.length - 1);

    const b = boardBounds(r.frames, r.bounds, r.terrain);
    const created = createBoard(b, { bounds: r.bounds, terrain: r.terrain });
    layer = created.layer;
    board.replaceChildren(created.svg);

    legend.replaceChildren(
      el("span", {}, [el("i", { class: "rp-sw-party" }), " Party"]),
      el("span", {}, [el("i", { class: "rp-sw-enemy" }), " Enemies"]),
      ...terrainLegendItems(r.bounds, r.terrain),
      el("span", { text: "Dashed square: shared square (count shown)" }),
      el("span", { text: "Gold outline: active turn" }),
    );

    if (room.carryoverIn) {
      carryoverBox.replaceChildren(renderCarryoverCard(`Carryover into Room ${room.roomNumber}`, room.carryoverIn));
    } else {
      carryoverBox.replaceChildren();
    }

    log.replaceChildren();
    items = [];
    const start = el("li", { class: "rp-step" });
    start.append(el("div", { class: "rp-sh", text: `Room ${room.roomNumber} start · initiative order: ${r.meta.turnOrder.map((id) => roster.get(id).name).join(", ")}` }));
    for (const note of r.unattached) start.append(logLine(note));
    log.append(start);
    items.push(start);
    for (const step of r.steps) {
      const li = el("li", { class: "rp-step" });
      const jump = el("button", { type: "button", class: "rp-sh" });
      jump.append(
        el("b", { text: `#${step.index}` }),
        ` R${step.round} · `,
        el("span", { class: `rp-who side-${step.side === "enemy" ? "enemy" : "party"}`, text: step.actorName }),
        ` · ${step.intent || "action"}`,
      );
      if (step.driver) jump.append(el("span", { class: "idc", text: ` ${step.driver}` }));
      jump.addEventListener("click", () => dispatch({ type: "seek", value: step.index }), both);
      li.append(jump);
      for (const line of step.lines) li.append(logLine(line));
      if (step.rationale) {
        const why = el("details", { class: "rp-why" });
        why.append(el("summary", { text: "Rationale" }), el("p", { text: step.rationale }));
        li.append(why);
      }
      log.append(li);
      items.push(li);
    }
  }

  document.addEventListener("keydown", (event) => {
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    const target = event.target;
    const tag = target && target.tagName;
    if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA" || (target && target.isContentEditable)) return;
    if (event.key === " " && (tag === "BUTTON" || tag === "SUMMARY" || tag === "A")) return;
    const cmd = keyCommand(event.key, { shiftKey: event.shiftKey });
    if (!cmd) return;
    event.preventDefault();
    dispatch(cmd);
  }, both);

  function dispatch(cmd) {
    const was = state.playing;
    state = reduceDungeonPlayer(state, cmd, roomTurns);
    if (state.playing && !was) {
      window.clearInterval(me.timer);
      me.timer = window.setInterval(() => dispatch({ type: "tick" }), PLAY_INTERVAL_MS);
    } else if (!state.playing && me.timer) {
      window.clearInterval(me.timer);
      me.timer = 0;
    }
    paint();
  }

  function paint() {
    if (renderedRoom !== state.roomIndex) mountRoom(state.roomIndex);
    const room = dungeon.rooms[state.roomIndex];
    const r = room.replay;
    const i = state.index;
    const frame = r.frames[i];
    const label = dungeonStepLabel(dungeon, state.roomIndex, i);

    roomBtns.forEach((b, idx) => {
      const active = idx === state.roomIndex;
      b.classList.toggle("primary", active);
      b.setAttribute("aria-pressed", active ? "true" : "false");
    });

    slider.value = String(i);
    slider.setAttribute("aria-valuetext", label);
    pos.textContent = label;
    play.textContent = state.playing ? "Pause" : "Play";
    play.setAttribute("aria-label", state.playing ? "Pause" : "Play");
    play.setAttribute("aria-pressed", state.playing ? "true" : "false");

    const atStart = state.roomIndex === 0 && i === 0;
    const atEnd = state.roomIndex === dungeon.rooms.length - 1 && i === r.frames.length - 1;
    first.disabled = prev.disabled = atStart;
    next.disabled = last.disabled = atEnd;

    paintBoard(layer, frame, i > 0 ? r.frames[i - 1] : null, roster);
    paintRoster(rosterBox, frame, roster);

    const hasNextRoom = state.roomIndex < dungeon.rooms.length - 1;
    if (hasNextRoom && i === r.frames.length - 1) {
      const upcoming = dungeon.rooms[state.roomIndex + 1];
      const nextBtn = el("button", {
        type: "button",
        class: "btn primary",
        text: `Continue to Room ${upcoming.roomNumber}: ${shortRoomLabel(upcoming.name, dungeon.meta.dungeonName)} →`,
      });
      nextBtn.addEventListener("click", () => dispatch({ type: "selectRoom", value: upcoming.index }), both);
      const restNote = room.restAfter
        ? (room.restAfter.taken ? "Short rest taken before next room." : "No short rest taken before next room.")
        : "Party advances directly to next room.";
      nextRoomBox.replaceChildren(
        el("div", { class: "panel pad rp-carryover" }, [
          el("div", { class: "rp-ut" }, [el("strong", { text: `Room ${room.roomNumber} complete` }), el("span", { class: "hint", text: restNote })]),
          nextBtn,
        ]),
      );
    } else {
      nextRoomBox.replaceChildren();
    }

    items.forEach((li, n) => {
      li.hidden = n > i;
      li.classList.toggle("on", n === i);
      if (n === i) li.setAttribute("aria-current", "step");
      else li.removeAttribute("aria-current");
    });
    const current = items[i];
    if (current) {
      const top = current.offsetTop;
      if (top < log.scrollTop || top + current.offsetHeight > log.scrollTop + log.clientHeight) {
        log.scrollTop = Math.max(0, top + current.offsetHeight - log.clientHeight);
      }
    }
  }

  paint();
  return {
    dispose() {
      local.abort();
    },
  };
}

function shortRoomLabel(roomName, dungeonName) {
  const prefix = `${dungeonName} — `;
  const cleaned = roomName.startsWith(prefix) ? roomName.slice(prefix.length) : roomName;
  return cleaned.replace(/^Room\s+\d+:\s*/i, "") || roomName;
}

function renderCarryoverCard(title, carryover) {
  const head = el("div", { class: "rp-ut" }, [
    el("strong", { text: title }),
    el("span", { class: `pill ${carryover.restTaken ? "full" : ""}`, text: carryover.restTaken ? "Short rest taken" : "No short rest" }),
  ]);
  const list = el("ul", { class: "rp-carry-list" });
  for (const m of carryover.members) {
    const parts = [];
    if (m.hpFromPrev !== null && m.hpFromPrev !== m.hpEntering) {
      parts.push(`HP ${m.hpFromPrev} → ${m.hpEntering}/${m.hpMax}`);
    } else {
      parts.push(`HP ${m.hpEntering}/${m.hpMax}`);
    }
    if (!m.alive) parts.push("dead");
    if (m.hitDiceSpent > 0) {
      const rolls = m.hitDiceRolls.length ? ` [${m.hitDiceRolls.join(", ")}]` : "";
      parts.push(`spent ${m.hitDiceSpent} HD${rolls}`);
    }
    if (m.hitDiceRemaining !== null) parts.push(`${m.hitDiceRemaining} HD left`);
    for (const res of m.resourcesRecovered) parts.push(`${res.name.replaceAll("_", " ")} +${res.amount}`);
    for (const sl of m.slotsRecovered) parts.push(`L${sl.level} slot +${sl.amount}`);
    list.append(
      el("li", { class: "rp-carry-row" }, [
        el("strong", { text: m.name }),
        el("span", { class: "hint", text: parts.join(" · ") }),
      ]),
    );
  }
  return el("div", { class: "panel pad rp-carryover" }, [head, list]);
}

function dungeonSummaryBadges(dungeon, source) {
  const m = dungeon.meta;
  const row = el("div", { class: "rp-badges" });
  row.append(el("h2", { text: m.dungeonName }));
  const win = m.winner === "party" || m.winner === "enemy" ? m.winner : "other";
  row.append(
    el("span", { class: `pill rp-win-${win}`, text: `Winner: ${m.winner}` }),
    el("span", { class: "pill", text: `Rooms: ${m.roomsCleared}/${m.totalRooms} cleared` }),
    el("span", { class: "pill", text: `Seed ${m.seed}` }),
    el("span", { class: "pill", text: `${m.rounds} ${m.rounds === 1 ? "round" : "rounds"} · ${m.totalActions} actions` }),
  );
  if (m.tier !== null || m.partyLevel !== null) {
    const bits = [];
    if (m.tier !== null) bits.push(`Tier ${m.tier}`);
    if (m.partyLevel !== null) bits.push(`L${m.partyLevel}`);
    row.append(el("span", { class: "pill", text: bits.join(" · ") }));
  }
  const s = m.score;
  if (s.composite !== null) {
    const parts = [
      ["outcome", s.outcome],
      ["legality", s.legality],
      ["tactical", s.tactical],
      ["coordination", s.coordination],
      ["conservation", s.resourceConservation],
    ].filter(([, v]) => v !== null);
    row.append(el("span", {
      class: "pill full",
      text: `Score ${s.composite}${s.side ? ` (${s.side})` : ""}`,
      title: parts.map(([k, v]) => `${k} ${v}`).join(" · "),
    }));
  }
  if (m.violations) row.append(el("span", { class: "pill omit", text: `${m.violations} rejected ${m.violations === 1 ? "attempt" : "attempts"}` }));
  row.append(el("code", { class: "idc", title: m.digest, text: `digest ${m.digest.slice(0, 12)}…` }));
  const facts = el("p", { class: "g-status" });
  const seatNote = formatPartySeats(m.partySeats);
  facts.append(`Dungeon (${m.roomsPlayed} of ${m.totalRooms} rooms recorded) · Party: ${seatNote || m.partyDriver} · Enemies: ${m.enemyDriver} · `);
  if (source.kind === "built-in") {
    facts.append(`Built-in: ${source.row.id}`);
    if (source.row.writeup) {
      facts.append(" · ");
      facts.append(el("a", { href: `${REPO_BLOB}${source.row.writeup}`, text: "Session writeup" }));
    }
  } else {
    facts.append(`Local file: ${source.name}`);
  }
  return el("div", {}, [row, facts]);
}
