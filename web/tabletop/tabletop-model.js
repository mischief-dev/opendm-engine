/**
 * Pure state, menu, and click logic for the local tabletop served by
 * `bin/srd-web`. No DOM; every function here runs in Node tests.
 *
 * The server is the authority: the browser only proposes an action, and
 * the engine accepts or rejects it. These helpers fail closed: a response
 * that does not match the expected shape renders no board and no actions.
 * All strings from the server are untrusted (they include LLM table talk)
 * and are only ever rendered with textContent.
 */

import { tokenLabels, validateBounds, validateTerrain } from "../lib/replay-model.js";

export const STATUSES = new Set(["builder", "ready", "running", "awaiting_input", "short_rest", "finished", "paused", "error"]);
export const REACTION_POLICIES = new Set(["manual", "conserve", "auto", "none"]);
export const DM_STYLES = new Set(["classic", "terse", "cinematic"]);
export const NARRATION_KINDS = new Set(["scene", "action", "rest", "finish"]);
export const NARRATION_SOURCES = new Set(["llm", "offline"]);
export const CATEGORIES = ["attack", "spell", "move", "tactical", "turn"];
export const CATEGORY_TITLES = { attack: "Attacks", spell: "Spells", move: "Movement", tactical: "Actions", turn: "Turn" };
const TOKEN_RE = /^[A-Za-z0-9_-]{20,128}$/;
const MAX_ITEMS = 400;
const MAX_UNITS = 200;
const COORD = 100000;
/** Board padding around the furthest token, and the most extra board drawn for movement. */
const PAD_FT = 10;
const MOVE_VIEW_CAP_FT = 60;

const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const isInt = (v) => Number.isInteger(v);
const isStr = (v) => typeof v === "string";
const isPos = (p) => isObj(p) && isInt(p.x) && isInt(p.y) && Math.abs(p.x) <= COORD && Math.abs(p.y) <= COORD;
const strList = (v) => Array.isArray(v) && v.every(isStr);
const snap = (v) => Math.floor(v / 5) * 5;

/**
 * Read the launch token from `#token=...`. The fragment is never sent to
 * the server, and the page removes it from the address bar after reading.
 * @param {string} hash
 * @returns {string | null}
 */
export function readToken(hash) {
  const m = /^#token=([^&]*)$/.exec(String(hash || ""));
  return m && TOKEN_RE.test(m[1]) ? m[1] : null;
}

/**
 * Request headers for an API call. With no launch token (the page is behind
 * the hosted-playtest gateway, which injects the bearer, #181) nothing is sent.
 * @param {string | null} token
 * @returns {Record<string, string>}
 */
export function authHeaders(token) {
  return token ? { Authorization: `Bearer ${token}` } : {};
}

/**
 * Cookie policy for an API call. A local page (with its launch token) sends no
 * cookies. Behind the gateway the session cookie must go along, because it is
 * how the gateway routes each tester to their own srd-web child. The gateway
 * strips it before forwarding.
 * @param {string | null} token
 * @returns {"omit" | "same-origin"}
 */
export function credentialsFor(token) {
  return token ? "omit" : "same-origin";
}

/**
 * Validate one `/api/state` payload. Anything unexpected is an error, and
 * the page then shows the errors instead of a board or menu.
 * @param {unknown} raw
 * @returns {{ ok: true, errors: [], state: object } | { ok: false, errors: string[], state: null }}
 */
export function validateState(raw) {
  const errors = [];
  const fail = (msg) => {
    errors.push(msg);
    return { ok: false, errors, state: null };
  };
  if (!isObj(raw)) return fail("The server reply is not a JSON object.");
  if (!STATUSES.has(raw.status)) return fail(`Unknown session status ${JSON.stringify(String(raw.status)).slice(0, 40)}.`);
  if (!isObj(raw.features) || !["nl", "save", "out_trace", "resume"].every((k) => typeof raw.features[k] === "boolean")) {
    errors.push("features is malformed.");
  } else {
    for (const optKey of ["restart", "edit_builder", "save_build", "narrator"]) {
      if (optKey in raw.features && typeof raw.features[optKey] !== "boolean") {
        errors.push(`features.${optKey} must be a boolean.`);
      }
    }
  }
  if (!Array.isArray(raw.log) || !raw.log.every((l) => isObj(l) && isInt(l.seq) && isStr(l.text))) errors.push("log is malformed.");
  if (!isInt(raw.log_next)) errors.push("log_next must be an integer.");
  if (raw.decision !== null && !isInt(raw.decision)) errors.push("decision must be an integer or null.");
  const menu = checkMenu(raw.menu);
  errors.push(...menu);
  if (raw.view !== null) errors.push(...checkView(raw.view));
  if (raw.status === "awaiting_input" && (raw.view === null || raw.decision === null || !raw.menu.length)) {
    errors.push("The server is waiting for input but sent no menu.");
  }
  for (const key of ["error", "notice", "pause_reason", "trace_path"]) {
    if (raw[key] !== null && raw[key] !== undefined && !isStr(raw[key])) errors.push(`${key} must be a string or null.`);
  }
  if ("trace_autosaved" in raw && typeof raw.trace_autosaved !== "boolean") {
    errors.push("trace_autosaved must be a boolean.");
  }
  if (raw.result !== null && raw.result !== undefined && !isObj(raw.result)) errors.push("result must be an object or null.");
  if ("build_written" in raw && typeof raw.build_written !== "boolean") errors.push("build_written must be a boolean.");
  if ("human_reactions" in raw && raw.human_reactions !== null && (!isStr(raw.human_reactions) || !REACTION_POLICIES.has(raw.human_reactions))) {
    errors.push("human_reactions must be manual, conserve, auto, or none.");
  }
  if ("dm_style" in raw && raw.dm_style !== null && (!isStr(raw.dm_style) || !DM_STYLES.has(raw.dm_style))) {
    errors.push("dm_style must be classic, terse, cinematic, or null.");
  }
  if ("narration" in raw && raw.narration !== undefined) {
    if (!Array.isArray(raw.narration) || raw.narration.length > 500 || !raw.narration.every(validateNarrationEntry)) {
      errors.push("narration is malformed.");
    }
  }
  if ("narration_next" in raw && raw.narration_next !== undefined && (!isInt(raw.narration_next) || raw.narration_next < 0)) {
    errors.push("narration_next must be a non-negative integer.");
  }
  if ("narration_pending" in raw && raw.narration_pending !== undefined && typeof raw.narration_pending !== "boolean") {
    errors.push("narration_pending must be a boolean.");
  }
  if (raw.party_info !== undefined && !checkPartyInfo(raw.party_info)) errors.push("party_info is malformed.");
  if (raw.seat_activity !== undefined && raw.seat_activity !== null && !checkSeatActivity(raw.seat_activity)) {
    errors.push("seat_activity is malformed.");
  }
  if (errors.length) return { ok: false, errors: errors.slice(0, 12), state: null };
  return { ok: true, errors: [], state: raw };
}

function checkSeatActivity(act) {
  if (!isObj(act)) return false;
  if ("thinking" in act && act.thinking !== null) {
    const t = act.thinking;
    if (!isObj(t) || !isStr(t.actor_id) || !isStr(t.actor_name) || !isStr(t.profile_id) || !isStr(t.label)) {
      return false;
    }
  }
  if ("fallbacks" in act && act.fallbacks !== null) {
    if (!Array.isArray(act.fallbacks) || act.fallbacks.length > MAX_UNITS) return false;
    for (const f of act.fallbacks) {
      if (
        !isObj(f) ||
        !isStr(f.actor_id) ||
        !isStr(f.actor_name) ||
        !isStr(f.profile_id) ||
        !isStr(f.label) ||
        !isStr(f.reason) ||
        !isInt(f.count) ||
        f.count < 1
      ) {
        return false;
      }
    }
  }
  return true;
}

function checkPartyInfo(info) {
  if (!isObj(info)) return false;
  const rows = Object.values(info);
  return rows.length <= MAX_UNITS && rows.every((r) => isObj(r) && isStr(r.label) && isStr(r.class) && isInt(r.level));
}

function checkMenu(menu) {
  if (!Array.isArray(menu)) return ["menu must be a list."];
  if (menu.length > MAX_ITEMS) return ["menu is too long."];
  const out = [];
  menu.forEach((m, i) => {
    const ok =
      isObj(m) && m.index === i + 1 && CATEGORIES.includes(m.category) && isStr(m.label) && isStr(m.summary) &&
      isObj(m.intent) && isStr(m.intent.type) && isObj(m.meta);
    if (!ok) out.push(`menu item ${i + 1} is malformed.`);
  });
  return out.slice(0, 4);
}

function checkView(view) {
  if (!isObj(view)) return ["view must be an object."];
  const out = [];
  const me = view.self;
  if (!isObj(me) || !isStr(me.id) || !isStr(me.name) || !isPos(me.position) || !isInt(me.hp) || !isInt(me.hp_max) ||
    !isInt(me.ac) || !isInt(me.movement_remaining_ft) || !isInt(me.speed_ft) || !strList(me.conditions) || !isObj(me.resources)) {
    out.push("view.self is malformed.");
  } else if ("reaction_policy" in me && me.reaction_policy !== null && (!isStr(me.reaction_policy) || !REACTION_POLICIES.has(me.reaction_policy))) {
    out.push("view.self.reaction_policy is malformed.");
  }
  if (!isInt(view.round)) out.push("view.round must be an integer.");
  if (!Array.isArray(view.allies) || !Array.isArray(view.enemies)) return [...out, "view.allies and view.enemies must be lists."];
  if (view.allies.length + view.enemies.length > MAX_UNITS) out.push("Too many combatants.");
  for (const a of view.allies) {
    if (!isObj(a) || !isStr(a.id) || !isStr(a.name) || !isPos(a.position) || !isInt(a.hp) || !isInt(a.hp_max) || !isInt(a.ac) ||
      typeof a.alive !== "boolean" || !strList(a.conditions)) {
      out.push("an ally entry is malformed.");
      break;
    }
  }
  for (const e of view.enemies) {
    // Opponents carry a public HP band only. Exact HP or AC here means the payload is wrong, so refuse it.
    if (!isObj(e) || !isStr(e.id) || !isStr(e.name) || !isPos(e.position) || typeof e.alive !== "boolean" || !isStr(e.hp_band) ||
      !strList(e.conditions) || "hp" in e || "hp_max" in e || "ac" in e) {
      out.push("an opponent entry is malformed.");
      break;
    }
  }
  if (!Array.isArray(view.table_talk) || !Array.isArray(view.recent_events)) out.push("view talk and events must be lists.");
  if ("bounds" in view && view.bounds !== null) out.push(...validateBounds(view.bounds));
  if ("terrain" in view && view.terrain !== null) out.push(...validateTerrain(view.terrain));
  return out;
}

/**
 * Units and roster for board-view.js from the active seat's view.
 * Opponents get `hpMax: null` and `ac: null`, so the shared painter shows
 * their public band instead of numbers.
 * @param {object} view a validated view
 */
export function boardModel(view, partyInfo = {}) {
  const me = view.self;
  const mySide = me.side === "enemy" ? "enemy" : "party";
  const theirSide = mySide === "party" ? "enemy" : "party";
  const rows = [
    { id: me.id, name: me.name, side: mySide, hpMax: me.hp_max, ac: me.ac, unit: unitOf(me, me.position, me.hp, true) },
    ...view.allies.map((a) => ({ id: a.id, name: a.name, side: mySide, hpMax: a.hp_max, ac: a.ac, unit: unitOf(a, a.position, a.hp, a.alive) })),
    ...view.enemies.map((e) => ({ id: e.id, name: e.name, side: theirSide, hpMax: null, ac: null, unit: { ...unitOf(e, e.position, 0, e.alive), hpBand: e.hp_band } })),
  ];
  const labels = tokenLabels(rows.map((r) => r.name));
  const info = isObj(partyInfo) ? partyInfo : {};
  const roster = new Map(
    rows.map((r, i) => {
      const pc = Object.hasOwn(info, r.id) && isObj(info[r.id]) ? info[r.id] : null;
      return [r.id, { id: r.id, name: r.name, side: r.side, hpMax: r.hpMax, ac: r.ac, label: labels[i], subtitle: pc ? pc.label : null, hasSheet: !!pc }];
    }),
  );
  const frame = { activeId: me.id, units: rows.map((r) => r.unit) };
  return {
    roster,
    frame,
    bounds: boardBoundsFor(view),
    battlefieldBounds: view.bounds || null,
    terrain: view.terrain || null,
  };
}

function unitOf(row, pos, hp, alive) {
  const ds = isObj(row.death_saves) ? row.death_saves : {};
  return {
    id: row.id,
    x: pos.x,
    y: pos.y,
    hp,
    alive,
    conditions: [...row.conditions].sort(),
    concentration: isStr(row.concentration) ? row.concentration : null,
    effects: strList(row.effects) ? [...row.effects].sort() : [],
    deathSaves: { successes: isInt(ds.successes) ? ds.successes : 0, failures: isInt(ds.failures) ? ds.failures : 0 },
  };
}

/**
 * Board extent: every token plus padding, plus the active combatant's
 * movement (capped) so reachable squares are visible and clickable.
 */
export function boardBoundsFor(view) {
  const pts = [view.self.position, ...view.allies.map((a) => a.position), ...view.enemies.map((e) => e.position)];
  const reach = Math.min(MOVE_VIEW_CAP_FT, Math.max(0, view.self.movement_remaining_ft));
  let minX = Math.min(...pts.map((p) => p.x)) - PAD_FT;
  let minY = Math.min(...pts.map((p) => p.y)) - PAD_FT;
  let maxX = Math.max(...pts.map((p) => p.x)) + PAD_FT;
  let maxY = Math.max(...pts.map((p) => p.y)) + PAD_FT;
  const room = view.bounds || null;
  if (room) {
    minX = Math.min(minX, room.min_x - 5);
    minY = Math.min(minY, room.min_y - 5);
    maxX = Math.max(maxX, room.max_x + 5);
    maxY = Math.max(maxY, room.max_y + 5);
  } else {
    minX = Math.min(minX, view.self.position.x - reach);
    minY = Math.min(minY, view.self.position.y - reach);
    maxX = Math.max(maxX, view.self.position.x + reach);
    maxY = Math.max(maxY, view.self.position.y + reach);
  }
  const terrain = view.terrain || null;
  if (terrain) {
    for (const pair of [...(terrain.walls || []), ...(terrain.difficult_terrain || [])]) {
      minX = Math.min(minX, pair[0] - 5);
      minY = Math.min(minY, pair[1] - 5);
      maxX = Math.max(maxX, pair[0] + 5);
      maxY = Math.max(maxY, pair[1] + 5);
    }
    for (const c of terrain.cover || []) {
      minX = Math.min(minX, c.x - 5);
      minY = Math.min(minY, c.y - 5);
      maxX = Math.max(maxX, c.x + 5);
      maxY = Math.max(maxY, c.y + 5);
    }
  }
  const x = snap(minX);
  const y = snap(minY);
  return { x, y, w: snap(maxX) + 5 - x, h: snap(maxY) + 5 - y };
}

/** 5e grid distance in feet (Chebyshev, 5 ft per square). */
export function distanceFt(a, b) {
  return Math.max(Math.abs(a.x - b.x), Math.abs(a.y - b.y));
}

function inRoomBounds(x, y, room) {
  if (!room) return true;
  return x >= room.min_x && x <= room.max_x && y >= room.min_y && y <= room.max_y;
}

/**
 * Squares the active combatant could walk to with its remaining movement,
 * inside the board (and battlefield bounds / around walls & difficult terrain),
 * not counting occupied squares. This is a hint for the highlight; the engine
 * still validates every move.
 */
export function reachableSquares(view, bounds) {
  const me = view.self;
  if (!me.resources || me.speed_ft <= 0) return [];
  const isProne = me.conditions.includes("prone");
  const baseCost = isProne ? 2 : 1;
  const budget = me.movement_remaining_ft;
  if (budget < 5 * baseCost) return [];
  const taken = occupiedSquares(view);
  const room = view.bounds || null;
  const terrain = view.terrain || null;
  const walls = new Set((terrain && terrain.walls ? terrain.walls : []).map(([wx, wy]) => `${wx},${wy}`));
  const diff = new Set((terrain && terrain.difficult_terrain ? terrain.difficult_terrain : []).map(([dx, dy]) => `${dx},${dy}`));

  if (walls.size > 0 || diff.size > 0) {
    const sx = snap(me.position.x);
    const sy = snap(me.position.y);
    const dist = new Map([[`${sx},${sy}`, 0]]);
    const queue = [{ x: sx, y: sy, cost: 0 }];
    while (queue.length) {
      queue.sort((a, b) => a.cost - b.cost);
      const cur = queue.shift();
      const key = `${cur.x},${cur.y}`;
      if (cur.cost > dist.get(key)) continue;
      for (const stepX of [-5, 0, 5]) {
        for (const stepY of [-5, 0, 5]) {
          if (stepX === 0 && stepY === 0) continue;
          const nx = cur.x + stepX;
          const ny = cur.y + stepY;
          if (nx < bounds.x || nx >= bounds.x + bounds.w || ny < bounds.y || ny >= bounds.y + bounds.h) continue;
          if (!inRoomBounds(nx, ny, room)) continue;
          const nKey = `${nx},${ny}`;
          if (walls.has(nKey)) continue;
          if (stepX !== 0 && stepY !== 0 && (walls.has(`${cur.x + stepX},${cur.y}`) || walls.has(`${cur.x},${cur.y + stepY}`))) {
            continue;
          }
          const stepMult = 1 + (isProne ? 1 : 0) + (diff.has(nKey) ? 1 : 0);
          const nextCost = cur.cost + 5 * stepMult;
          if (nextCost > budget) continue;
          if (nextCost < (dist.get(nKey) ?? Infinity)) {
            dist.set(nKey, nextCost);
            queue.push({ x: nx, y: ny, cost: nextCost });
          }
        }
      }
    }
    const out = [];
    for (const key of dist.keys()) {
      if (key === `${sx},${sy}` || taken.has(key)) continue;
      const [x, y] = key.split(",").map(Number);
      out.push({ x, y });
    }
    return out;
  }

  const out = [];
  for (let x = bounds.x; x < bounds.x + bounds.w; x += 5) {
    for (let y = bounds.y; y < bounds.y + bounds.h; y += 5) {
      if (!inRoomBounds(x, y, room)) continue;
      const d = distanceFt(me.position, { x, y });
      if (d === 0 || d * baseCost > budget || taken.has(`${x},${y}`)) continue;
      out.push({ x, y });
    }
  }
  return out;
}

function occupiedSquares(view) {
  const taken = new Set();
  for (const u of [view.self, ...view.allies, ...view.enemies]) {
    if (u.alive === false) continue;
    taken.add(`${snap(u.position.x)},${snap(u.position.y)}`);
  }
  return taken;
}

/** Snap a board point in feet to its 5-ft square. */
export function squareAt(x, y) {
  return { x: snap(x), y: snap(y) };
}

/** Whether a single menu item acts on one combatant (attack, spell, help, heal). */
export function itemTargetsId(item, id) {
  if (!id || !item || !item.intent) return false;
  const it = item.intent;
  if (it.type === "end_turn" || it.type === "move" || it.type === "reroll") return false;
  if (it.target_id === id) return true;
  return Array.isArray(it.target_ids) && it.target_ids.includes(id);
}

/** Menu items that act on one combatant (attack, spell, help, heal). */
export function itemsTargeting(menu, id) {
  return menu.filter((m) => itemTargetsId(m, id));
}

/**
 * Reconcile a selected combatant target against the latest validated session state (#166).
 *
 * Keeps the target selected across actions within a turn (e.g. Extra Attack or moving
 * closer) and across turn boundaries into the next turn, clearing it when:
 * - combat ends or leaves active play (builder, short_rest, finished, paused, error, ready),
 * - the target is missing from the board or defeated (`alive === false`),
 * - no legal action can target it while the active seat still has action capacity or
 *   can target another combatant right now.
 *
 * @param {string | null} pickedId
 * @param {object | null} nextState
 * @returns {{ id: string | null, reason: string | null }}
 */
export function reconcilePickedTarget(pickedId, nextState) {
  if (!pickedId || !nextState) return { id: null, reason: null };
  const status = nextState.status;
  if (status !== "awaiting_input" && status !== "running") {
    return { id: null, reason: null };
  }
  const view = nextState.view;
  if (status === "running") {
    if (view) {
      const who = [view.self, ...(view.allies || []), ...(view.enemies || [])].find((u) => u && u.id === pickedId);
      if (who && who.alive === false) {
        return { id: null, reason: `${who.name} was defeated.` };
      }
    }
    return { id: pickedId, reason: null };
  }
  if (!view) return { id: null, reason: null };
  const all = [view.self, ...(view.allies || []), ...(view.enemies || [])];
  const who = all.find((u) => u && u.id === pickedId);
  if (!who) return { id: null, reason: null };
  if (who.alive === false) {
    return { id: null, reason: `${who.name} was defeated.` };
  }
  const menu = Array.isArray(nextState.menu) ? nextState.menu : [];
  if (itemsTargeting(menu, pickedId).length > 0) {
    return { id: pickedId, reason: null };
  }
  const r = view.self && isObj(view.self.resources) ? view.self.resources : {};
  const hasMainAction = Boolean(r.action || r.surge_action || Number(r.attacks_remaining) > 0);
  const selfId = view.self ? view.self.id : null;
  const canTargetOther = menu.some((m) => {
    const it = m && m.intent;
    if (!it || it.type === "end_turn" || it.type === "move" || it.type === "reroll") return false;
    if (it.target_id && it.target_id !== selfId) return true;
    return Array.isArray(it.target_ids) && it.target_ids.some((tid) => tid && tid !== selfId);
  });
  if (!hasMainAction && !canTargetOther) {
    // Turn actions are spent (waiting to End turn); keep target ready for next turn.
    return { id: pickedId, reason: null };
  }
  return { id: null, reason: `No legal action targets ${who.name} right now.` };
}

/**
 * What a click on a square means. Returns one of
 * - `{ type: "move", body }` for a reachable empty square,
 * - `{ type: "targets", id, name, items }` for a combatant with legal actions on it,
 * - `{ type: "none", reason }` otherwise (nothing is sent).
 * @param {object} view a validated view
 * @param {object[]} menu a validated menu
 * @param {{ x: number, y: number }} sq
 * @param {{ x: number, y: number }[]} reachable
 */
export function clickAction(view, menu, sq, reachable) {
  if (!menu.length) return { type: "none", reason: "It is not your turn." };
  const here = [view.self, ...view.allies, ...view.enemies].filter(
    (u) => u.alive !== false && snap(u.position.x) === sq.x && snap(u.position.y) === sq.y,
  );
  if (here.length) {
    for (const u of here) {
      const items = itemsTargeting(menu, u.id);
      if (items.length) return { type: "targets", id: u.id, name: u.name, items };
    }
    if (here.some((u) => u.id === view.self.id)) return { type: "none", reason: "That is your square." };
    return { type: "none", reason: `No legal action targets ${here[0].name} right now.` };
  }
  if (reachable.some((r) => r.x === sq.x && r.y === sq.y)) {
    return { type: "move", body: { kind: "move", x: sq.x, y: sq.y } };
  }
  if (view.bounds && !inRoomBounds(sq.x, sq.y, view.bounds)) {
    return { type: "none", reason: `(${sq.x}, ${sq.y}) is outside the battlefield bounds.` };
  }
  if (view.terrain && Array.isArray(view.terrain.walls) && view.terrain.walls.some(([wx, wy]) => wx === sq.x && wy === sq.y)) {
    return { type: "none", reason: `(${sq.x}, ${sq.y}) is blocked by a wall.` };
  }
  return { type: "none", reason: `(${sq.x}, ${sq.y}) is out of your movement this turn.` };
}

/** Menu grouped by category, in a fixed order. */
export function groupMenu(menu) {
  return CATEGORIES.map((category) => ({ category, title: CATEGORY_TITLES[category], items: menu.filter((m) => m.category === category) })).filter(
    (g) => g.items.length,
  );
}

/** Request body for a menu item. */
export function menuBody(item, decision) {
  return { kind: "menu", index: item.index, decision };
}

/**
 * Move body from the typed coordinates of the keyboard form, or an error.
 * @returns {{ ok: true, body: object } | { ok: false, error: string }}
 */
export function moveBodyFromInput(xText, yText, decision) {
  const x = Number(String(xText).trim());
  const y = Number(String(yText).trim());
  if (!Number.isInteger(x) || !Number.isInteger(y) || String(xText).trim() === "" || String(yText).trim() === "") {
    return { ok: false, error: "Enter whole numbers of feet for x and y." };
  }
  if (x % 5 || y % 5) return { ok: false, error: "x and y must be multiples of 5 (one square is 5 ft)." };
  return { ok: true, body: { kind: "move", x, y, decision } };
}

/** CSS kind for one line of the session's text stream (the same lines the terminal prints). */
export function logKind(text) {
  const t = String(text).trim();
  if (t.startsWith("! Rejected")) return "violation";
  if (/^\[[^\]]+ says\]:/.test(t)) return "talk";
  if (t.startsWith("* ")) return "hook";
  if (t.startsWith("---") || t.startsWith("===")) return "head";
  if (t.startsWith("[")) return "sys";
  return "plain";
}

/** Lines in `incoming` that are newer than `lastSeq`, so a poll and a POST reply never duplicate. */
export function newLines(incoming, lastSeq) {
  return incoming.filter((l) => l.seq > lastSeq).sort((a, b) => a.seq - b.seq);
}

/** Safe download name from a Content-Disposition header. */
export function downloadName(header, fallback = "srd-web.trace.json") {
  const m = /filename="([A-Za-z0-9._-]{1,120})"/.exec(String(header || ""));
  return m ? m[1] : fallback;
}

/** Short human status line. */
export function statusText(state) {
  switch (state.status) {
    case "builder":
      return "Encounter Builder";
    case "ready":
      return "Starting…";
    case "running": {
      const thinking = state.seat_activity && state.seat_activity.thinking;
      if (thinking && thinking.actor_name) {
        return thinking.label
          ? `${thinking.actor_name} (${thinking.label}) is thinking…`
          : `${thinking.actor_name} is thinking…`;
      }
      return "AI seats are acting…";
    }
    case "awaiting_input":
      return `Your move: ${state.view ? state.view.self.name : ""}`;
    case "short_rest":
      return "Short Rest intermission";
    case "finished":
      return state.result ? `Match over · ${String(state.result.winner)} wins` : "Match over";
    case "paused":
      return state.pause_reason === "save" ? "Paused after save" : "Session ended";
    default:
      return "Session error";
  }
}

/** Concise warning lines for any live LLM seats that fell back to heuristic tactics (#180). */
export function seatFallbackSummary(state) {
  const rows = state && state.seat_activity && Array.isArray(state.seat_activity.fallbacks)
    ? state.seat_activity.fallbacks
    : [];
  return rows.map((f) => {
    const label = f.label ? ` (${f.label})` : "";
    const times = f.count > 1 ? ` [${f.count}×]` : "";
    return `${f.actor_name}${label} used tactical fallback${times}: ${f.reason}`;
  });
}

/**
 * Pure model for the unified finish screen on `bin/srd-web` (#134 Scope 2).
 * Returns null unless the session is finished. Otherwise returns summary copy
 * and the exact three unified actions: Export trace, Replay, and Play again.
 * @param {object | null} state
 */
export function finishActions(state) {
  if (!state || state.status !== "finished") return null;
  const r = isObj(state.result) ? state.result : null;
  const isDungeon = r != null && isInt(r.rooms_cleared) && isInt(r.total_rooms);
  const winner = r && isStr(r.winner) ? r.winner : "unknown";
  const title = isDungeon
    ? `Dungeon finished · ${winner} wins (${r.rooms_cleared}/${r.total_rooms} rooms cleared)`
    : `Match finished · ${winner} wins`;
  const parts = [];
  if (r && isInt(r.rounds)) parts.push(`${r.rounds} ${r.rounds === 1 ? "round" : "rounds"}`);
  if (r && isInt(r.actions)) parts.push(`${r.actions} ${r.actions === 1 ? "action" : "actions"}`);
  if (r && typeof r.composite_score === "number" && Number.isFinite(r.composite_score)) {
    parts.push(`Score ${r.composite_score}`);
  }
  if (state.trace_written) {
    if (state.trace_autosaved && isStr(state.trace_path) && state.trace_path) {
      parts.push(`Trace auto-saved (${state.trace_path})`);
    } else if (isStr(state.trace_path) && state.trace_path) {
      parts.push(`Trace written (${state.trace_path})`);
    } else {
      parts.push("Trace written (--out-trace)");
    }
  }
  if (state.build_written) parts.push("Build saved (--save-build)");
  const canRestart = !(state.features && state.features.restart === false);
  const canEditBuilder = Boolean(state.features && state.features.edit_builder === true);
  const actions = [
    { id: "export", label: "Export trace", enabled: true },
    { id: "replay", label: "Replay", enabled: true },
    { id: "play_again", label: "Play again", enabled: canRestart },
  ];
  if (canEditBuilder) {
    actions.push({ id: "edit_builder", label: "Edit & Rerun", enabled: true });
  }
  return {
    title,
    summary: parts.join(" · "),
    actions,
  };
}

/**
 * True when the tabletop URL hash points at the local `#/replay` view.
 * @param {string} hash
 */
export function isReplayHash(hash) {
  return String(hash || "").replace(/\/+$/, "") === "#/replay";
}

/** Stable identifier for the active human turn (`"<round>:<actor_id>"`), or null if no view. */
export function turnKey(stateOrView) {
  const view = isObj(stateOrView) && "view" in stateOrView ? stateOrView.view : stateOrView;
  if (!isObj(view) || !isObj(view.self) || !isStr(view.self.id) || !isInt(view.round)) return null;
  return `${view.round}:${view.self.id}`;
}

const STOP_HOOK_RE = /dropped|move ends|stopped|opportunity attack|incapacitated|blocked|occupied|bounds/i;

function moveStopReason(actionOutcome, incomingLog) {
  if (isObj(actionOutcome) && isStr(actionOutcome.reason) && actionOutcome.reason.trim()) {
    return actionOutcome.reason.trim();
  }
  const hooks = [];
  if (isObj(actionOutcome) && Array.isArray(actionOutcome.narrative_hooks)) {
    for (const h of actionOutcome.narrative_hooks) {
      if (isStr(h) && h.trim()) hooks.push(h.trim());
    }
  }
  if (Array.isArray(incomingLog)) {
    for (const line of incomingLog) {
      const text = isObj(line) && isStr(line.text) ? line.text.trim() : isStr(line) ? line.trim() : "";
      if (!text) continue;
      if (text.startsWith("* ")) hooks.push(text.slice(2).trim());
    }
  }
  const matched = hooks.find((h) => STOP_HOOK_RE.test(h));
  if (matched) return matched;
  if (isObj(actionOutcome) && Array.isArray(actionOutcome.events)) {
    const oa = actionOutcome.events.find((e) => isObj(e) && e.type === "opportunity_attack");
    if (oa) return "stopped by an Opportunity Attack.";
  }
  return "";
}

/**
 * Compute the next clickNote text after a state refresh (#83).
 *
 * - Clears on new turn (round or active seat changed), terminal state, or action error.
 * - Replaces "Moving to (x, y)…" with the resolved move outcome ("Moved to (x, y)." or
 *   "Move stopped at (x, y): ...") based on `actionOutcome.state_diff.position_changes`,
 *   `actionOutcome.events`, or the updated `nextState.view.self.position`.
 * - Clears any stale note after any other action completes.
 *
 * @param {{
 *   prevState?: object | null,
 *   nextState?: object | null,
 *   currentNote?: string,
 *   pendingMove?: { actorId?: string, from?: { x: number, y: number }, to: { x: number, y: number } } | null,
 *   incomingLog?: Array<{ seq?: number, text: string } | string>,
 *   actionError?: string | null,
 *   actionOutcome?: { events?: object[], state_diff?: { position_changes?: object[] }, narrative_hooks?: string[], reason?: string } | null,
 *   afterAction?: boolean,
 * }} opts
 * @returns {string}
 */
export function resolveClickNote({
  prevState = null,
  nextState = null,
  currentNote = "",
  pendingMove = null,
  incomingLog = [],
  actionError = null,
  actionOutcome = null,
  afterAction = false,
} = {}) {
  if (!isObj(nextState)) return "";
  if (nextState.status === "finished" || nextState.status === "paused" || nextState.status === "error") {
    return "";
  }
  const prevTurn = turnKey(prevState);
  const nextTurn = turnKey(nextState);
  if (prevTurn && nextTurn && prevTurn !== nextTurn) return "";
  if (actionError) return "";

  const decisionChanged = isObj(prevState) && prevState.decision !== nextState.decision;
  const actionResolved = Boolean(afterAction || actionOutcome || decisionChanged || nextState.status !== "running");

  if (isObj(pendingMove) && isPos(pendingMove.to) && actionResolved) {
    let resolvedPos = null;
    if (isObj(actionOutcome?.state_diff) && Array.isArray(actionOutcome.state_diff.position_changes)) {
      const changes = actionOutcome.state_diff.position_changes;
      const match = changes.find(
        (c) => isObj(c) && (!pendingMove.actorId || c.id === pendingMove.actorId) && isPos(c.after),
      );
      if (match) resolvedPos = match.after;
      else if (isPos(pendingMove.from)) resolvedPos = pendingMove.from;
      else if (isPos(nextState.view?.self?.position)) resolvedPos = nextState.view.self.position;
    } else if (Array.isArray(actionOutcome?.events)) {
      const movedEv = actionOutcome.events.find(
        (e) => isObj(e) && e.type === "moved" && (!pendingMove.actorId || e.actor_id === pendingMove.actorId) && isPos(e.to_pos),
      );
      if (movedEv) resolvedPos = movedEv.to_pos;
      else if (isPos(pendingMove.from)) resolvedPos = pendingMove.from;
      else if (isPos(nextState.view?.self?.position)) resolvedPos = nextState.view.self.position;
    } else if (isPos(nextState.view?.self?.position)) {
      resolvedPos = nextState.view.self.position;
    } else if (isPos(pendingMove.from)) {
      resolvedPos = pendingMove.from;
    }

    if (!resolvedPos) return "";
    if (resolvedPos.x === pendingMove.to.x && resolvedPos.y === pendingMove.to.y) {
      return `Moved to (${resolvedPos.x}, ${resolvedPos.y}).`;
    }
    const reason = moveStopReason(actionOutcome, incomingLog);
    return reason
      ? `Move stopped at (${resolvedPos.x}, ${resolvedPos.y}): ${reason}`
      : `Move stopped at (${resolvedPos.x}, ${resolvedPos.y}).`;
  }

  if (afterAction || decisionChanged || nextState.status === "running") return "";
  return isStr(currentNote) ? currentNote : "";
}

/**
 * The party PC (with a sheet) standing on square `sq`, if any. Clicking it opens the read-only sheet instead of
 * moving or targeting (#335). Only ids in `party_info` count, so a DM seat keeps its normal targeting.
 */
export function sheetAt(view, partyInfo, sq) {
  if (!isObj(partyInfo)) return null;
  const units = [view.self, ...view.allies];
  const u = units.find((x) => snap(x.position.x) === sq.x && snap(x.position.y) === sq.y && Object.hasOwn(partyInfo, x.id));
  return u ? u.id : null;
}

const ABILITY_NAMES = { str: "STR", dex: "DEX", con: "CON", int: "INT", wis: "WIS", cha: "CHA" };
const RESOURCE_NAMES = {
  second_wind: "Second Wind",
  action_surge: "Action Surge",
  lay_on_hands: "Lay on Hands",
  channel_divinity: "Channel Divinity",
  arcane_recovery: "Arcane Recovery",
};

/** `fighter-second-wind` -> `Fighter Second Wind`, `skill-insight` -> `Skill Insight`. */
export function prettySlug(slug) {
  return String(slug)
    .split(":")
    .pop()
    .split(/[-_]+/)
    .filter(Boolean)
    .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
    .join(" ");
}

const signed = (n) => (n >= 0 ? `+${n}` : String(n));

/** Validate one `/api/sheet` reply. Returns a list of problems (empty when it's usable). */
export function validateSheet(raw) {
  const out = [];
  if (!isObj(raw)) return ["The sheet reply is not a JSON object."];
  if (!isStr(raw.id) || !isStr(raw.name) || !isStr(raw.label)) out.push("sheet identity is malformed.");
  if (!Array.isArray(raw.abilities) || raw.abilities.length !== 6 || !raw.abilities.every((a) => isObj(a) && isStr(a.key) && isInt(a.score) && isInt(a.mod) && isInt(a.save))) {
    out.push("sheet abilities are malformed.");
  }
  for (const k of ["ac", "hp", "hp_max", "speed_ft", "proficiency_bonus"]) if (!isInt(raw[k])) out.push(`sheet ${k} must be an integer.`);
  for (const k of ["skills", "weapons", "features", "feats", "conditions", "feat_spellcasting"]) if (!Array.isArray(raw[k])) out.push(`sheet ${k} must be a list.`);
  return out.slice(0, 6);
}

/**
 * Sections of a read-only character sheet as plain label/value rows. The view renders them with textContent only.
 * @returns {{ title: string, rows: { label: string, value: string }[] }[]}
 */
export function sheetSections(sh) {
  const sections = [];
  const sub = [sh.species, sh.subspecies ? `(${sh.subspecies})` : "", sh.background ? `· ${sh.background}` : ""].filter(Boolean).join(" ");
  const hp = `${sh.hp}/${sh.hp_max}${sh.temp_hp ? ` (+${sh.temp_hp} temp)` : ""}`;
  sections.push({
    title: "Overview",
    rows: [
      { label: "Class", value: sh.label },
      { label: "Origin", value: sub || "—" },
      { label: "HP", value: hp },
      { label: "AC", value: sh.ac_breakdown ? `${sh.ac} (${sh.ac_breakdown})` : String(sh.ac) },
      { label: "Speed", value: `${sh.speed_ft} ft` },
      { label: "Initiative", value: signed(sh.initiative) },
      { label: "Proficiency bonus", value: signed(sh.proficiency_bonus) },
      { label: "Passive Perception", value: String(sh.passive_perception) },
      ...(sh.darkvision_ft ? [{ label: "Darkvision", value: `${sh.darkvision_ft} ft` }] : []),
      ...(sh.damage_resistances.length ? [{ label: "Resistances", value: sh.damage_resistances.map(prettySlug).join(", ") }] : []),
    ],
  });
  sections.push({
    title: "Abilities and saves",
    rows: sh.abilities.map((a) => ({
      label: ABILITY_NAMES[a.key] || a.key.toUpperCase(),
      value: `${a.score} (${signed(a.mod)}) · save ${signed(a.save)}${a.save_proficient ? " ●" : ""}`,
    })),
  });
  sections.push({
    title: "Skills",
    rows: sh.skills.map((k) => ({ label: `${prettySlug(k.key)}${k.proficient ? " ●" : ""}`, value: signed(k.bonus) })),
  });
  sections.push({
    title: "Weapons and masteries",
    rows: [
      ...sh.weapons.map((w) => ({
        label: w.name,
        value: `${signed(w.attack_bonus)} to hit · ${w.damage} · ${w.range}${w.mastery ? ` · mastery: ${prettySlug(w.mastery)}` : ""}${w.properties.length ? ` · ${w.properties.map(prettySlug).join(", ")}` : ""}`,
      })),
      ...(sh.extra_attacks > 1 ? [{ label: "Attacks per action", value: String(sh.extra_attacks) }] : []),
    ],
  });
  sections.push({
    title: "Features, feats and traits",
    rows: [
      { label: "Features", value: sh.features.map(prettySlug).join(", ") || "—" },
      { label: "Feats", value: sh.feats.map(prettySlug).join(", ") || "—" },
      { label: "Traits", value: sh.traits.map(prettySlug).join(", ") || "—" },
    ],
  });
  const spellRows = [];
  const sc = sh.spellcasting;
  if (sc) {
    spellRows.push({ label: "Class spellcasting", value: `${sc.ability.toUpperCase()} · save DC ${sc.save_dc} · attack ${signed(sc.attack_bonus)}` });
    const slotKeys = Object.keys(sc.slots_max).sort((a, b) => Number(a) - Number(b));
    if (slotKeys.length) {
      const live = sc.slots && typeof sc.slots === "object";
      spellRows.push({
        label: live ? "Slots left" : "Slots (max)",
        value: slotKeys.map((k) => `L${k}: ${live ? `${sc.slots[k] ?? 0}/${sc.slots_max[k]}` : sc.slots_max[k]}`).join(" · "),
      });
    }
    spellRows.push({ label: "Cantrips", value: sc.cantrips.map(prettySlug).join(", ") || "—" });
    spellRows.push({ label: "Prepared", value: sc.prepared_spells.map(prettySlug).join(", ") || "—" });
  }
  for (const b of sh.feat_spellcasting) {
    const free = Object.entries(b.free_casts_max).map(([k, n]) => `${prettySlug(k)} ${n}/Long Rest`).join(", ");
    spellRows.push({
      label: `${prettySlug(b.feat)} (${prettySlug(b.list)})`,
      value: `${b.ability.toUpperCase()} · save DC ${b.save_dc} · attack ${signed(b.attack_bonus)} · cantrips: ${b.cantrips.map(prettySlug).join(", ")} · spell: ${b.spells.map(prettySlug).join(", ")}${free ? ` · free: ${free}` : ""}`,
    });
  }
  if (spellRows.length) sections.push({ title: "Spells", rows: spellRows });
  const stateRows = [];
  for (const [k, r] of Object.entries(sh.resources || {})) {
    const unit = k === "lay_on_hands" ? " HP" : "";
    stateRows.push({ label: RESOURCE_NAMES[k] || prettySlug(k), value: r.remaining === null ? `max ${r.max}${unit}` : `${r.remaining}/${r.max}${unit}` });
  }
  if (sh.hit_dice) stateRows.push({ label: "Hit Dice", value: `${sh.hit_dice.remaining}/${sh.hit_dice.max} d${sh.hit_dice.die}` });
  if (sh.heroic_inspiration !== null && sh.heroic_inspiration !== undefined) stateRows.push({ label: "Heroic Inspiration", value: sh.heroic_inspiration ? "yes" : "no" });
  stateRows.push({ label: "Conditions", value: sh.conditions.map(prettySlug).join(", ") || "none" });
  if (sh.concentration) stateRows.push({ label: "Concentrating", value: prettySlug(sh.concentration) });
  if (sh.effects && sh.effects.length) stateRows.push({ label: "Effects", value: sh.effects.map(prettySlug).join(", ") });
  if (sh.live !== "self") stateRows.push({ label: "Note", value: "Live slots and resources show on this character's own turn." });
  sections.push({ title: "Conditions and resources", rows: stateRows });
  return sections;
}

// ---- number-key action selection (#345) --------------------------------------

export const KEY_BUFFER_MS = 600;

/**
 * One key press for picking a Legal Actions row by number. Pure: the page owns the timer and the DOM.
 * - A digit extends the buffer when that still names a row, else starts a new buffer from the digit.
 * - The buffer is chosen at once when no longer number could follow (e.g. "3" in a 9-row list, "12" in 15 rows);
 *   otherwise the page waits `KEY_BUFFER_MS` (`wait: true`) or for Enter.
 * - Enter chooses the buffer if there is one; Escape and other keys only clear it (Esc keeps its normal meaning).
 * @param {string} buffer digits typed so far
 * @param {string} key KeyboardEvent.key
 * @param {number} count number of rows (rows are numbered 1..count)
 * @returns {{ buffer: string, choose: number | null, wait: boolean, handled: boolean }}
 */
export function numberKeyStep(buffer, key, count) {
  const n = Math.max(0, Math.floor(Number(count) || 0));
  const idle = { buffer: "", choose: null, wait: false, handled: false };
  if (/^[0-9]$/.test(key)) {
    if (n === 0) return idle;
    const valid = (s) => s !== "" && s[0] !== "0" && Number(s) >= 1 && Number(s) <= n;
    let next = String(buffer || "") + key;
    if (!valid(next)) next = key;
    if (!valid(next)) return { ...idle, handled: true };
    const longer = Number(next) * 10 <= n;
    return longer ? { buffer: next, choose: null, wait: true, handled: true } : { buffer: "", choose: Number(next), wait: false, handled: true };
  }
  if (key === "Enter" && buffer) {
    const v = Number(buffer);
    return { buffer: "", choose: v >= 1 && v <= n ? v : null, wait: false, handled: true };
  }
  return idle;
}

/** Hint shown beside Legal Actions. */
export function numberKeyHint(count, buffer = "") {
  if (!count) return "";
  if (buffer) return `Choosing ${buffer}… (Enter to confirm)`;
  return count <= 9 ? `Press 1–${count} to choose.` : `Type 1–${count} to choose (Enter confirms a short number).`;
}

const TYPING_TAGS = new Set(["INPUT", "TEXTAREA", "SELECT"]);

/**
 * Whether number keys may act right now (#345, #113 MF1). Checked on each key press and again right before a
 * buffered choice is sent, so a choice never fires after focus moved into a field or a dialog opened.
 * @param {{ activeTag?: string, editable?: boolean, dialogOpen?: boolean, status?: string, busy?: boolean, menuLength?: number }} ctx
 */
export function numberKeyAllowed(ctx) {
  const typing = !!ctx.editable || TYPING_TAGS.has(String(ctx.activeTag || "").toUpperCase());
  return !typing && !ctx.dialogOpen && ctx.status === "awaiting_input" && !ctx.busy && (Number(ctx.menuLength) || 0) > 0;
}

/**
 * Whether a page event cancels a pending number-key buffer (#113 MF1): a dialog or sheet opening, focus entering
 * a field, or any pointer press (the player is doing something else now).
 * @param {"dialog-open" | "focusin" | "pointerdown" | string} kind
 * @param {{ targetTag?: string, editable?: boolean }} [ctx]
 */
export function cancelsNumberBuffer(kind, ctx = {}) {
  if (kind === "dialog-open" || kind === "pointerdown") return true;
  if (kind === "focusin") return !!ctx.editable || TYPING_TAGS.has(String(ctx.targetTag || "").toUpperCase());
  return false;
}

// ---- "Since your last turn" compact activity feed (#168) --------------------

export const RECENT_FEED_DEFAULT_LIMIT = 4;
const TURN_HEAD_RE = /^---\s*Round\s+(\d+)\s*\|\s*(.+?)\s*\(([^)]+)\)\s*---$/;
const ROOM_BANNER_RE = /^===\s*(?:5e 2024|Resumed 5e 2024|Starting Dungeon|Room\s+(?:\d+|Cleared))/i;

/** True when the player controls one specific combatant seat (not `"party"` or `"dm"`). */
export function isSingleSeat(seat) {
  return isStr(seat) && seat.trim() !== "" && seat !== "party" && seat !== "dm";
}

/**
 * Extract the other seats' actions since the human player's previous turn (#168).
 *
 * Pure: consumes accumulated `{ seq, text }` log lines (and optional `view.recent_events`
 * fallback when no turn headers have arrived yet) and returns items newest-first so
 * single-seat players can see what allies and enemies did without scrolling the page.
 *
 * @param {Array<{ seq?: number, text: string }>} logEntries
 * @param {{
 *   seat?: string | null,
 *   activeActorName?: string | null,
 *   fallbackEvents?: string[] | null,
 *   expanded?: boolean,
 *   limit?: number,
 * }} [opts]
 */
export function recentActionsSinceLastTurn(logEntries, opts = {}) {
  const limit = Math.max(1, Number(opts.limit) || RECENT_FEED_DEFAULT_LIMIT);
  const expanded = Boolean(opts.expanded);
  const singleSeat = isSingleSeat(opts.seat);
  const activeName = isStr(opts.activeActorName) && opts.activeActorName.trim() ? opts.activeActorName.trim() : null;

  const blocks = [];
  let curBlock = null;
  const rows = Array.isArray(logEntries) ? logEntries : [];
  for (let i = 0; i < rows.length; i += 1) {
    const entry = rows[i];
    const raw = isObj(entry) && isStr(entry.text) ? entry.text : isStr(entry) ? entry : "";
    const text = raw.trim();
    if (!text) continue;
    const seq = isObj(entry) && isInt(entry.seq) ? entry.seq : i + 1;

    if (ROOM_BANNER_RE.test(text)) {
      blocks.length = 0;
      curBlock = null;
      continue;
    }
    const hm = TURN_HEAD_RE.exec(text);
    if (hm) {
      curBlock = {
        round: Number(hm[1]),
        actorName: hm[2].trim(),
        driver: hm[3].trim(),
        isHuman: hm[3].trim().toLowerCase() === "human",
        events: [],
      };
      blocks.push(curBlock);
      continue;
    }
    if (!curBlock) continue;
    const kind = logKind(text);
    if (kind === "hook") {
      const clean = text.slice(2).trim();
      if (clean) {
        curBlock.events.push({
          seq,
          round: curBlock.round,
          actorName: curBlock.actorName,
          kind: "hook",
          text: clean,
        });
      }
    } else if (kind === "talk") {
      curBlock.events.push({
        seq,
        round: curBlock.round,
        actorName: curBlock.actorName,
        kind: "talk",
        text,
      });
    }
  }

  const isOwnTurn = (b) => {
    if (!b.isHuman) return false;
    if (singleSeat && activeName) return b.actorName === activeName;
    return true;
  };

  let items = [];
  if (blocks.length) {
    let endIdx = blocks.length;
    if (isOwnTurn(blocks[blocks.length - 1])) {
      endIdx = blocks.length - 1;
    }
    let startIdx = 0;
    for (let i = endIdx - 1; i >= 0; i -= 1) {
      if (isOwnTurn(blocks[i])) {
        startIdx = i + 1;
        break;
      }
    }
    const collected = [];
    for (let i = startIdx; i < endIdx; i += 1) {
      const b = blocks[i];
      if (isOwnTurn(b)) continue;
      for (const ev of b.events) collected.push(ev);
    }
    items = collected.reverse();
  } else if (Array.isArray(opts.fallbackEvents) && opts.fallbackEvents.length) {
    items = opts.fallbackEvents
      .filter((s) => isStr(s) && s.trim())
      .map((s, idx) => ({
        seq: idx + 1,
        round: null,
        actorName: null,
        kind: "hook",
        text: s.trim(),
      }))
      .reverse();
  }

  const visible = expanded ? items : items.slice(0, limit);
  const hiddenCount = Math.max(0, items.length - visible.length);
  return {
    singleSeat,
    items,
    visible,
    total: items.length,
    hiddenCount,
    expanded,
  };
}

// ---- AI DM / Narrator Chronicle helpers (#179) ------------------------------

/** Validate one canonical narration entry from `/api/state`. */
export function validateNarrationEntry(entry) {
  if (!isObj(entry)) return false;
  if (!isInt(entry.seq) || entry.seq < 1) return false;
  if (!isStr(entry.kind) || !NARRATION_KINDS.has(entry.kind)) return false;
  if (entry.round !== null && !isInt(entry.round)) return false;
  if (entry.room_index !== null && !isInt(entry.room_index)) return false;
  if (!isStr(entry.text)) return false;
  if (!isStr(entry.source) || !NARRATION_SOURCES.has(entry.source)) return false;
  return true;
}

/** Deduplicate and sort incoming narration entries strictly after `lastSeq`. */
export function newNarrationEntries(entries, lastSeq = 0) {
  const floor = isInt(lastSeq) ? lastSeq : 0;
  const seen = new Set();
  const out = [];
  for (const entry of Array.isArray(entries) ? entries : []) {
    if (!validateNarrationEntry(entry)) continue;
    if (entry.seq <= floor || seen.has(entry.seq)) continue;
    seen.add(entry.seq);
    out.push(entry);
  }
  out.sort((a, b) => a.seq - b.seq);
  return out;
}

// ---- Help-against-enemy availability guard (#177) --------------------------

const INCAPACITATING_CONDITIONS = new Set(["incapacitated", "paralyzed", "petrified", "stunned", "unconscious"]);
export const HELP_DISABLED_REASON = "No conscious, able ally can benefit from Help.";

/**
 * True when `view.allies` includes at least one alive, >0 HP ally who is not incapacitated (#177).
 * Under 2024 SRD, Help (assist an attack) only grants Advantage to an ally's next attack roll.
 */
export function hasConsciousAbleAlly(view) {
  if (!isObj(view) || !Array.isArray(view.allies)) return false;
  return view.allies.some((ally) => {
    if (!isObj(ally) || ally.alive !== true || !isInt(ally.hp) || ally.hp <= 0) return false;
    const conds = Array.isArray(ally.conditions) ? ally.conditions : [];
    return !conds.some((c) => isStr(c) && INCAPACITATING_CONDITIONS.has(c.trim().toLowerCase()));
  });
}

/**
 * Short tooltip reason why a menu item is unavailable in the tabletop UI, or null if actionable (#177).
 * Defense-in-depth alongside engine `compute_legal_actions` and `build_human_action_menu`.
 */
export function menuItemDisabledReason(item, view) {
  if (!isObj(item) || !isObj(item.intent)) return null;
  if (item.intent.type === "help" && isStr(item.intent.target_id) && item.intent.target_id.trim() !== "") {
    if (!hasConsciousAbleAlly(view)) return HELP_DISABLED_REASON;
  }
  return null;
}
