/**
 * Pure model code for the AI DM table (#224): fog-of-war map state, delta
 * application, drag-preview paths, the tiny typed-move grammar, and the
 * one-line texts built from engine results. No DOM here, so web/tests can
 * run it under node.
 *
 * Positions are engine feet on a 5-ft grid. A tile id is "x,y" (feet).
 * Tile states are hidden, remembered and visible, and they are monotonic:
 * a known tile never goes back to hidden. Tokens are kept only on tiles the
 * viewer sees now (the viewer's own token is the one exception).
 */

export const TILE_FT = 5;
export const EXPLORATION_MOVE_FT = 30;
const TOKEN_RE = /^[A-Za-z0-9_-]{32,256}$/;
const MAX_COORD_FT = 1000;

/** The launch token from a `#token=...` fragment, or null. */
export function readToken(hash) {
  const m = /^#token=([^&]*)$/.exec(String(hash || ""));
  return m && TOKEN_RE.test(m[1]) ? m[1] : null;
}

/** @param {string|null} token */
export function authHeaders(token) {
  return token ? { Authorization: `Bearer ${token}` } : {};
}

export function tileId(pos) {
  const x = Math.floor(Number(pos.x) / TILE_FT) * TILE_FT;
  const y = Math.floor(Number(pos.y) / TILE_FT) * TILE_FT;
  return `${x},${y}`;
}

export function parseTileId(id) {
  const m = /^(-?\d+),(-?\d+)$/.exec(String(id));
  return m ? { x: Number(m[1]), y: Number(m[2]) } : null;
}

// ---------------------------------------------------------------------------
// Map model
// ---------------------------------------------------------------------------

/** An empty map for one viewer (nothing known yet). */
export function emptyMap(viewerId = "") {
  return { viewerId, eventId: 0, turn: 0, bounds: { min_x: 0, min_y: 0, max_x: 0, max_y: 0 }, tiles: {}, vis: {}, tokens: {}, objects: {} };
}

/** Model from a MapSnapshot (join, reconnect, viewer switch). */
export function mapFromSnapshot(snap) {
  const m = emptyMap(String(snap.viewer_id || ""));
  m.eventId = Number(snap.event_id) || 0;
  m.turn = Number(snap.turn) || 0;
  m.bounds = { ...m.bounds, ...(snap.bounds || {}) };
  for (const t of snap.tiles || []) m.tiles[t.id] = t;
  for (const [id, st] of Object.entries(snap.visibility || {})) {
    if ((st === "visible" || st === "remembered") && m.tiles[id]) m.vis[id] = st;
  }
  for (const t of snap.tokens || []) m.tokens[t.id] = t;
  for (const o of snap.objects || []) m.objects[o.id] = o;
  return enforceTokenRule(m);
}

function clone(model) {
  return {
    ...model,
    bounds: { ...model.bounds },
    tiles: { ...model.tiles },
    vis: { ...model.vis },
    tokens: { ...model.tokens },
    objects: { ...model.objects },
  };
}

/** "hidden" | "remembered" | "visible" for one tile id. */
export function tileState(model, id) {
  return model.vis[id] || "hidden";
}

/**
 * Apply one VisibilityDelta. Returns `{ model, applied }`. A delta for another
 * viewer, or one whose event id is not newer than the model's, is ignored
 * (`applied: false`), so a replayed or reordered delta can never move the map
 * backwards. The input model is not changed.
 */
export function applyDelta(model, delta) {
  if (!delta || typeof delta !== "object") return { model, applied: false, reason: "not a delta" };
  if (String(delta.viewer_id) !== model.viewerId) return { model, applied: false, reason: "other viewer" };
  const eid = Number(delta.event_id);
  if (!Number.isFinite(eid) || eid <= model.eventId) return { model, applied: false, reason: "stale" };
  const m = clone(model);
  m.eventId = eid;
  m.turn = Number(delta.turn) || m.turn;
  for (const t of delta.newly_visible || []) {
    m.tiles[t.id] = t;
    m.vis[t.id] = "visible";
  }
  let needsSnapshot = false;
  for (const id of delta.newly_remembered || []) {
    // Only a tile whose layout is known can be remembered; never hidden again.
    // With shared memory a teammate can teach us a tile we never saw: its id
    // comes without its layout, so the caller refetches the snapshot.
    if (m.tiles[id]) m.vis[id] = "remembered";
    else needsSnapshot = true;
  }
  for (const t of delta.tiles_changed || []) {
    if (m.tiles[t.id]) m.tiles[t.id] = t;
  }
  for (const id of delta.tokens_disappeared || []) delete m.tokens[id];
  for (const t of [...(delta.tokens_appeared || []), ...(delta.tokens_moved || [])]) m.tokens[t.id] = t;
  for (const o of [...(delta.objects_appeared || []), ...(delta.objects_changed || [])]) m.objects[o.id] = o;
  return { model: enforceTokenRule(m), applied: true, needsSnapshot };
}

/** Apply several deltas in event order. */
export function applyDeltas(model, deltas) {
  let m = model;
  let count = 0;
  let needsSnapshot = false;
  const sorted = [...(deltas || [])].sort((a, b) => Number(a.event_id) - Number(b.event_id));
  for (const d of sorted) {
    const r = applyDelta(m, d);
    m = r.model;
    if (r.applied) count += 1;
    if (r.needsSnapshot) needsSnapshot = true;
  }
  return { model: m, applied: count, needsSnapshot };
}

/** Drop any token that is not on a tile the viewer sees now (own token excepted). */
export function enforceTokenRule(model) {
  for (const [id, t] of Object.entries(model.tokens)) {
    if (id === model.viewerId) continue;
    if (tileState(model, tileId(t.pos)) !== "visible") delete model.tokens[id];
  }
  return model;
}

/** Every cell inside the bounds, in reading order. */
export function gridCells(bounds) {
  const out = [];
  for (let y = bounds.min_y; y <= bounds.max_y; y += TILE_FT) {
    for (let x = bounds.min_x; x <= bounds.max_x; x += TILE_FT) out.push({ id: `${x},${y}`, x, y });
  }
  return out;
}

/** The tooltip text: "(x,y) state [door|wall]". */
export function tileTitle(model, id) {
  const st = tileState(model, id);
  const t = model.tiles[id];
  const kind = st !== "hidden" && t && (t.terrain === "door" || t.terrain === "wall") ? ` ${t.terrain}` : "";
  return `(${id}) ${st}${kind}`;
}

/** CSS class list for one tile. A hidden tile never reveals its terrain. */
export function tileClasses(model, id) {
  const st = tileState(model, id);
  const cls = ["tile", `t-${st}`];
  const t = model.tiles[id];
  if (st !== "hidden" && t) {
    if (t.terrain === "wall") cls.push("t-wall");
    else if (t.terrain === "door") cls.push(t.blocks_move ? "t-door" : "t-door-open");
    else if (t.terrain === "difficult") cls.push("t-difficult");
  }
  return cls.join(" ");
}

// ---------------------------------------------------------------------------
// Movement
// ---------------------------------------------------------------------------

function passable(model, id) {
  const t = model.tiles[id];
  return Boolean(t) && tileState(model, id) !== "hidden" && !t.blocks_move && t.terrain !== "wall";
}

/**
 * Preview path from `from` to `to` over tiles the viewer already knows
 * (visible or remembered), never through a hidden tile, a wall, a closed door
 * or a visible token. 8-way, 5 ft a step, difficult terrain 10 ft. Returns
 * `{ ok, path: [tile ids], cost, reason }`. The engine still decides.
 */
export function previewPath(model, from, to, maxFt = EXPLORATION_MOVE_FT) {
  const start = tileId(from);
  const goal = tileId(to);
  if (start === goal) return { ok: false, path: [], cost: 0, reason: "same tile" };
  if (tileState(model, goal) === "hidden") return { ok: false, path: [], cost: 0, reason: "unknown tile" };
  if (!passable(model, goal)) return { ok: false, path: [], cost: 0, reason: "blocked" };
  const occupied = new Set(Object.values(model.tokens).filter((t) => t.id !== model.viewerId).map((t) => tileId(t.pos)));
  if (occupied.has(goal)) return { ok: false, path: [], cost: 0, reason: "occupied" };
  const dist = new Map([[start, 0]]);
  const prev = new Map();
  const open = [start];
  while (open.length) {
    open.sort((a, b) => dist.get(a) - dist.get(b));
    const cur = open.shift();
    if (cur === goal) break;
    const p = parseTileId(cur);
    for (const dx of [-TILE_FT, 0, TILE_FT]) {
      for (const dy of [-TILE_FT, 0, TILE_FT]) {
        if (!dx && !dy) continue;
        const nid = `${p.x + dx},${p.y + dy}`;
        if (!passable(model, nid) || (occupied.has(nid) && nid !== goal)) continue;
        const step = model.tiles[nid].terrain === "difficult" ? 2 * TILE_FT : TILE_FT;
        const nd = dist.get(cur) + step;
        if (nd > maxFt) continue;
        if (!dist.has(nid) || nd < dist.get(nid)) {
          dist.set(nid, nd);
          prev.set(nid, cur);
          if (!open.includes(nid)) open.push(nid);
        }
      }
    }
  }
  if (!dist.has(goal)) return { ok: false, path: [], cost: 0, reason: "too far or no known path" };
  const path = [goal];
  while (path[0] !== start) path.unshift(prev.get(path[0]));
  return { ok: true, path, cost: dist.get(goal), reason: "" };
}

/**
 * The tiny typed-move grammar: "move 15 30" or "move to 15,30" (feet,
 * absolute, multiples of 5). Anything richer belongs to the DM swarm's
 * free-text mapper. Returns `{ ok, to }` or `{ ok: false, error }`.
 */
export function parseMoveCommand(text) {
  const s = String(text || "").trim().toLowerCase();
  const m = /^(?:move|mv|m)\s+(?:to\s+)?\(?\s*(-?\d{1,4})\s*(?:,|\s)\s*(-?\d{1,4})\s*\)?$/.exec(s);
  if (!m) return { ok: false, error: 'Type "move 15 30" or "move to 15,30" (feet).' };
  const x = Number(m[1]);
  const y = Number(m[2]);
  if (Math.abs(x) > MAX_COORD_FT || Math.abs(y) > MAX_COORD_FT) return { ok: false, error: "That is off the map." };
  if (x % TILE_FT || y % TILE_FT) return { ok: false, error: "x and y must be multiples of 5 (one square is 5 ft)." };
  return { ok: true, to: { x, y } };
}

export function moveIntent(viewer, to) {
  return { type: "move", actor_id: viewer, to: { x: to.x, y: to.y } };
}

export function objectIntent(viewer, objectId, action) {
  return { type: "interact", actor_id: viewer, object: { actor_id: viewer, object_id: objectId, action } };
}

/** Enemy tokens the viewer sees now (combat targets). */
export function visibleEnemies(model) {
  return Object.values(model.tokens).filter((t) => t.side === "enemy" && tileState(model, tileId(t.pos)) === "visible");
}

/**
 * What the Attack controls offer: the weapon to select, the visible enemies it
 * can be used on from here, and a note when there are none. The server works
 * out each weapon's `targets`; without them every visible enemy is offered. The
 * wanted weapon is kept if the viewer has it, else the first with a target.
 */
export function attackOptions(model, weapons, wanted = null) {
  const list = weapons || [];
  const enemies = visibleEnemies(model);
  const inReach = (w) => (w && Array.isArray(w.targets) ? enemies.filter((t) => w.targets.includes(t.id)) : enemies);
  const weapon = list.find((w) => w.slug === wanted) || list.find((w) => inReach(w).length) || list[0] || null;
  const targets = inReach(weapon);
  let note = "";
  if (!enemies.length) note = "No enemy in view.";
  else if (!targets.length) note = `No target in reach or range with ${weapon.name}. Move closer or try another weapon.`;
  return { weapon: weapon ? weapon.slug : null, targets, note };
}

/** Objects on the clicked tile that the viewer knows of. */
export function objectsAt(model, id) {
  return Object.values(model.objects).filter((o) => tileId(o.pos) === id);
}

// ---------------------------------------------------------------------------
// Text
// ---------------------------------------------------------------------------

export function titleWords(slug) {
  const s = String(slug || "").replace(/[_-]+/g, " ").trim();
  return s ? s[0].toUpperCase() + s.slice(1) : "";
}

const WARN_STATES = new Set(["stuck", "barred", "locked", "jammed", "closed"]);
const OK_STATES = new Set(["open", "down", "broken", "unlocked", "empty", "pulled"]);

/** State pill: `{ label, tone }`, tone one of warning, success, neutral. */
export function statePill(state) {
  const s = String(state || "");
  const tone = WARN_STATES.has(s) ? "warning" : OK_STATES.has(s) ? "success" : "neutral";
  return { label: titleWords(s) || "Unknown", tone };
}

function rollText(r) {
  const dice = (r.rolls || []).join(", ");
  const mod = Number(r.modifier) || 0;
  const modText = mod ? ` ${mod > 0 ? "+" : "-"} ${Math.abs(mod)}` : "";
  if (r.kind === "damage") return `${titleWords(r.skill) || "Damage"} damage ${r.total} (${dice}${modText})`;
  // A DC is DM scope, even after resolution: only the total and the outcome show.
  const head = `${titleWords(r.skill) || "Check"} ${r.total} (d20 ${dice}${modText})`;
  return r.success == null ? head : `${head}, ${r.success ? "success" : "failure"}`;
}

/**
 * The Mechanics line, built only from a resolved PlayerObjectResult: the rolls
 * (total, skill, success), damage and `broke`. Never a DC, object HP or linked
 * effects; a linked object's change reaches the viewer only through its delta.
 */
export function mechanicsLine(result) {
  if (!result || typeof result !== "object") return "";
  const parts = [];
  for (const r of result.rolls || []) parts.push(`${rollText(r)}.`);
  if (!(result.rolls || []).length) parts.push(result.success ? "Automatic success." : "No effect.");
  if (result.damage) parts.push(`${result.damage} damage dealt.`);
  if (result.broke) parts.push("It breaks.");
  if (result.state_before !== result.state_after) parts.push(`${titleWords(result.state_before)} → ${titleWords(result.state_after)}.`);
  if ((result.items_transferred || []).length) parts.push(`${result.items_transferred.length} item(s) taken.`);
  if ((result.secrets_revealed || []).length) parts.push("Something is revealed.");
  if (result.noise) parts.push("Noisy.");
  return parts.join(" ");
}

/** The placeholder narration, a template line from the engine numbers only. */
export function templateLine(result, nameOf = (id) => id) {
  if (!result || typeof result !== "object") return "";
  const who = nameOf(result.actor_id);
  const what = nameOf(result.object_id);
  const roll = (result.rolls || [])[0];
  let nums = "";
  if (roll && roll.kind === "check") nums = ` (${roll.total})`;
  else if (roll && roll.kind === "damage") nums = ` (${result.damage} damage)`;
  return `${who} tries to ${String(result.action || "").replace(/_/g, " ")} the ${what}: ${result.success ? "success" : "failure"}${nums}.`;
}

/** The open choice the viewer may answer: `{ prompt, options, canAnswer }` or null. */
export function choiceModel(openChoice, viewer) {
  if (!openChoice || !Array.isArray(openChoice.options)) return null;
  const who = openChoice.for_actor_ids || [];
  return { id: openChoice.choice_id, prompt: String(openChoice.prompt || ""), options: openChoice.options, canAnswer: !who.length || who.includes(viewer) };
}

export function chooseIntent(viewer, choiceId, optionId) {
  return { type: "choose", actor_id: viewer, choice_id: choiceId, option_id: optionId };
}

export function rejectionLine(rej) {
  if (!rej) return "";
  return `Rejected: ${String(rej.reason || "refused").replace(/_/g, " ")}. ${rej.detail || ""}`.trim();
}

/** One line per hook for the placeholder log (ids only, as the hooks carry). */
export function hookLine(hook, nameOf = (id) => id) {
  const p = hook.payload || {};
  switch (hook.hook) {
    case "object_used":
      return `#${hook.event_id} object_used: ${templateLine(p.result, nameOf)}`;
    case "scene_enter":
      return `#${hook.event_id} scene_enter: ${p.room_name || p.room_id || "a room"}${p.first_visit ? " (first visit)" : ""}`;
    case "encounter_start":
      return `#${hook.event_id} encounter_start: ${(p.enemy_ids || []).length} enemies in view`;
    case "secret_revealed":
      return `#${hook.event_id} secret_revealed`;
    case "choice_prompt":
      return `#${hook.event_id} choice_prompt: ${p.prompt || p.choice_id || ""}`;
    case "resolution":
      return `#${hook.event_id} resolution: ${p.outcome || ""}`;
    case "party_status":
      return `#${hook.event_id} party_status: ${p.mode || ""}`;
    default:
      return `#${hook.event_id} ${hook.hook}`;
  }
}

/** The latest ObjectResult among hooks, or null. */
export function lastObjectResult(hooks) {
  let out = null;
  for (const h of hooks || []) if (h.hook === "object_used" && h.payload && h.payload.result) out = h.payload.result;
  return out;
}

/** Lobby seat validation: returns a list of problems (empty when fine). */
export function seatProblems(seats, settings, prefabIds) {
  const errs = [];
  const n = seats.length;
  if (n < settings.min_party || n > settings.max_party) errs.push(`Pick ${settings.min_party} to ${settings.max_party} seats.`);
  const ids = new Set();
  for (const s of seats) {
    if (!/^[a-z0-9][a-z0-9_-]{0,31}$/.test(s.seat_id)) errs.push(`Seat "${s.seat_id}" needs a short lowercase id.`);
    if (ids.has(s.seat_id)) errs.push(`Seat id "${s.seat_id}" is used twice.`);
    ids.add(s.seat_id);
    if (!prefabIds.includes(s.prefab_id)) errs.push(`Pick a character for seat "${s.seat_id}".`);
    if (s.seat !== "human" && s.seat !== "ai") errs.push(`Seat "${s.seat_id}" must be human or AI.`);
  }
  if (n && !seats.some((s) => s.seat === "human")) errs.push("At least one seat must be human.");
  return errs;
}

/** A default seat list: one per prefab up to `count`, the first human, the rest AI. */
export function defaultSeats(prefabs, count) {
  const out = [];
  for (let i = 0; i < count; i += 1) {
    const pf = prefabs[i % prefabs.length];
    const base = String(pf.id).toLowerCase().replace(/[^a-z0-9_-]/g, "") || "seat";
    out.push({ seat_id: i < prefabs.length ? base : `${base}-${i + 1}`, prefab_id: pf.id, seat: i === 0 ? "human" : "ai" });
  }
  return out;
}

/** One capital letter for a token. */
export function tokenLetter(name, id) {
  const s = String(name || id || "?").trim();
  return (s[0] || "?").toUpperCase();
}

/**
 * The Viewer panel's `[label, value]` rows. `toldId` is the server's
 * `told_event_id`: the last event this seat was told about. It is never the
 * session counter or the map's event id, which also move for things the seat
 * can't see. The party view has no such number, so it has no Event row.
 */
export function panelRows({ isTable, name, roomId, model, toldId }) {
  const counts = { visible: 0, remembered: 0 };
  for (const st of Object.values(model.vis)) counts[st] += 1;
  const room = !isTable && roomId ? roomId : null;
  return [
    ["Viewer", isTable ? "Table / stream - party union" : `${name}${room ? ` (${titleWords(room)})` : ""}`],
    ["Tiles", `${counts.visible} visible, ${counts.remembered} remembered`],
    ["Room status", room ? "Entered, revealed in line of sight" : "Unexplored rooms stay black"],
    ["Shared memory", "On (module default)"],
    ...(isTable ? [] : [["Event", `#${toldId}`]]),
  ];
}
