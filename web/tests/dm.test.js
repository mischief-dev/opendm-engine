import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { crisisModel, playPaused } from "../dm/dm-crisis.js";
import {
  applyDelta,
  applyDeltas,
  choiceModel,
  chooseIntent,
  defaultSeats,
  hookLine,
  mapFromSnapshot,
  mechanicsLine,
  parseMoveCommand,
  previewPath,
  readToken,
  rejectionLine,
  seatProblems,
  statePill,
  templateLine,
  tileClasses,
  tileState,
  tileTitle,
  visibleEnemies,
} from "../dm/dm-model.js";

function tile(x, y, extra = {}) {
  return { id: `${x},${y}`, pos: { x, y }, terrain: "floor", blocks_sight: false, blocks_move: false, cover: "none", light: "bright", room_id: null, ...extra };
}

function snapshot() {
  // A 4x3 strip: row y=0 visible x=0..10, a closed door at 15,0; row y=5 remembered x=0..5.
  const tiles = [tile(0, 0), tile(5, 0), tile(10, 0), tile(15, 0, { terrain: "door", blocks_move: true, blocks_sight: true }), tile(0, 5), tile(5, 5)];
  return {
    viewer_id: "bram",
    event_id: 3,
    turn: 1,
    bounds: { min_x: 0, min_y: 0, max_x: 20, max_y: 10 },
    tiles,
    visibility: { "0,0": "visible", "5,0": "visible", "10,0": "visible", "15,0": "visible", "0,5": "remembered", "5,5": "remembered" },
    tokens: [
      { id: "bram", pos: { x: 0, y: 0 }, detail: "full", side: "party", name: "Bram", hp: 12, hp_max: 12 },
      { id: "gob", pos: { x: 10, y: 0 }, detail: "full", side: "enemy", name: "Goblin", hp_band: "unhurt" },
    ],
    objects: [{ id: "door-1", kind: "door", pos: { x: 15, y: 0 }, state: "closed", name: "Door", actions: ["open"] }],
  };
}

function delta(over) {
  return {
    viewer_id: "bram",
    event_id: 4,
    turn: 2,
    newly_visible: [],
    newly_remembered: [],
    tiles_changed: [],
    tokens_appeared: [],
    tokens_moved: [],
    tokens_disappeared: [],
    objects_appeared: [],
    objects_changed: [],
    ...over,
  };
}

test("snapshot builds tile states; hidden is the default", () => {
  const m = mapFromSnapshot(snapshot());
  assert.equal(tileState(m, "0,0"), "visible");
  assert.equal(tileState(m, "0,5"), "remembered");
  assert.equal(tileState(m, "20,10"), "hidden");
  assert.equal(tileTitle(m, "15,0"), "(15,0) visible door");
  assert.equal(tileTitle(m, "20,10"), "(20,10) hidden");
  assert.match(tileClasses(m, "15,0"), /t-door\b/);
  assert.equal(tileClasses(m, "20,10"), "tile t-hidden");
});

test("delta: newly visible, remembered, tiles_changed for a door", () => {
  const m0 = mapFromSnapshot(snapshot());
  const { model: m1, applied } = applyDelta(
    m0,
    delta({
      newly_visible: [tile(20, 0)],
      newly_remembered: ["10,0"],
      tiles_changed: [tile(15, 0, { terrain: "door" })],
      objects_changed: [{ id: "door-1", kind: "door", pos: { x: 15, y: 0 }, state: "open", name: "Door", actions: ["close"] }],
    }),
  );
  assert.equal(applied, true);
  assert.equal(tileState(m1, "20,0"), "visible");
  assert.equal(tileState(m1, "10,0"), "remembered");
  assert.equal(m1.tiles["15,0"].blocks_move, false);
  assert.match(tileClasses(m1, "15,0"), /t-door-open/);
  assert.equal(m1.objects["door-1"].state, "open");
  // The input model is untouched.
  assert.equal(tileState(m0, "10,0"), "visible");
  assert.equal(m0.tiles["15,0"].blocks_move, true);
});

test("monotonic: stale or foreign deltas are ignored, known tiles never go hidden", () => {
  const m0 = mapFromSnapshot(snapshot());
  assert.equal(applyDelta(m0, delta({ event_id: 3, newly_visible: [tile(20, 0)] })).applied, false);
  assert.equal(applyDelta(m0, delta({ event_id: 2 })).applied, false);
  assert.equal(applyDelta(m0, delta({ viewer_id: "talia" })).applied, false);
  // A tile id we have no layout for can't become remembered; the caller refetches.
  const r = applyDelta(m0, delta({ newly_remembered: ["20,10"] }));
  assert.equal(tileState(r.model, "20,10"), "hidden");
  assert.equal(r.needsSnapshot, true);
  // Out-of-order batch: applied in event order, the older one then drops as stale.
  const { model, applied } = applyDeltas(m0, [delta({ event_id: 6, newly_remembered: ["0,0"] }), delta({ event_id: 5, newly_visible: [tile(20, 5)] })]);
  assert.equal(applied, 2);
  assert.equal(tileState(model, "0,0"), "remembered");
  assert.equal(model.eventId, 6);
  for (const id of Object.keys(m0.vis)) assert.notEqual(tileState(model, id), "hidden");
});

test("no token stays on a remembered or hidden tile (own token excepted)", () => {
  const m0 = mapFromSnapshot(snapshot());
  assert.deepEqual(Object.keys(m0.tokens).sort(), ["bram", "gob"]);
  // The goblin's tile leaves view, but the delta forgot to say it disappeared.
  const { model } = applyDelta(m0, delta({ newly_remembered: ["10,0", "0,0"] }));
  assert.equal(model.tokens.gob, undefined);
  assert.ok(model.tokens.bram, "own token stays");
  // A token placed on a remembered tile by a delta is dropped too.
  const r2 = applyDelta(m0, delta({ tokens_appeared: [{ id: "x", pos: { x: 0, y: 5 }, side: "enemy", detail: "full" }] }));
  assert.equal(r2.model.tokens.x, undefined);
  // A snapshot that carries one is cleaned on load.
  const s = snapshot();
  s.tokens.push({ id: "ghost", pos: { x: 5, y: 5 }, side: "enemy", detail: "full" });
  assert.equal(mapFromSnapshot(s).tokens.ghost, undefined);
  assert.deepEqual(visibleEnemies(m0).map((t) => t.id), ["gob"]);
});

test("drag preview uses only known, open tiles and the move budget", () => {
  const m = mapFromSnapshot(snapshot());
  const p = previewPath(m, { x: 0, y: 0 }, { x: 5, y: 5 });
  assert.equal(p.ok, true);
  assert.deepEqual(p.path, ["0,0", "5,5"]);
  assert.equal(p.cost, 5);
  assert.equal(previewPath(m, { x: 0, y: 0 }, { x: 20, y: 10 }).reason, "unknown tile");
  assert.equal(previewPath(m, { x: 0, y: 0 }, { x: 15, y: 0 }).reason, "blocked");
  assert.equal(previewPath(m, { x: 0, y: 0 }, { x: 10, y: 0 }).reason, "occupied");
  // Beyond 15,0 is a closed door: no known path through it.
  const after = applyDelta(m, delta({ newly_remembered: [], newly_visible: [tile(20, 0)] })).model;
  assert.equal(previewPath(after, { x: 0, y: 0 }, { x: 20, y: 0 }).ok, false);
  // Budget: 5 ft allows one step only.
  assert.equal(previewPath(m, { x: 0, y: 0 }, { x: 5, y: 0 }, 5).ok, true);
  const far = mapFromSnapshot({ ...snapshot(), tokens: [] });
  assert.equal(previewPath(far, { x: 0, y: 0 }, { x: 10, y: 0 }, 5).ok, false);
  assert.equal(previewPath(far, { x: 0, y: 0 }, { x: 10, y: 0 }, 10).ok, true);
});

test("typed move grammar", () => {
  assert.deepEqual(parseMoveCommand("move 15 30"), { ok: true, to: { x: 15, y: 30 } });
  assert.deepEqual(parseMoveCommand("move to 15,30"), { ok: true, to: { x: 15, y: 30 } });
  assert.deepEqual(parseMoveCommand("  Move to (20, 5) "), { ok: true, to: { x: 20, y: 5 } });
  assert.equal(parseMoveCommand("move 12 30").ok, false);
  assert.equal(parseMoveCommand("open the door").ok, false);
  assert.equal(parseMoveCommand("move 99999 0").ok, false);
  assert.equal(parseMoveCommand("").ok, false);
});

test("mechanics and template lines come from the PlayerObjectResult only, never a DC", () => {
  const result = {
    event_id: 9,
    actor_id: "bram",
    object_id: "lever-01",
    action: "pull",
    success: true,
    state_before: "stuck",
    state_after: "down",
    rolls: [{ kind: "check", skill: "athletics", rolls: [12], modifier: 4, total: 16, success: true }],
    damage: 0,
    broke: false,
    secrets_revealed: [],
    items_transferred: [],
    noise: false,
  };
  const names = { bram: "Bram", "lever-01": "rusted lever", "vault-door": "Vault door" };
  const nameOf = (id) => names[id] || id;
  assert.equal(mechanicsLine(result), "Athletics 16 (d20 12 + 4), success. Stuck → Down.");
  assert.equal(templateLine(result, nameOf), "Bram tries to pull the rusted lever: success (16).");
  // Even a stray dc on the payload is never shown.
  const leaky = { ...result, rolls: [{ ...result.rolls[0], dc: 15 }] };
  assert.doesNotMatch(mechanicsLine(leaky) + templateLine(leaky, nameOf), /DC|15\b/);
  const bash = { ...result, action: "bash", rolls: [{ kind: "damage", skill: "str", rolls: [3, 4], modifier: 3, total: 10 }], damage: 10, broke: true, state_before: "locked", state_after: "broken", noise: true };
  assert.equal(mechanicsLine(bash), "Str damage 10 (3, 4 + 3). 10 damage dealt. It breaks. Locked → Broken. Noisy.");
  assert.equal(rejectionLine({ reason: "barred", detail: "It won't move. Something bars it." }), "Rejected: barred. It won't move. Something bars it.");
  assert.equal(statePill("stuck").tone, "warning");
  assert.equal(statePill("broken").tone, "success");
  assert.match(hookLine({ hook: "object_used", event_id: 9, payload: { result } }, nameOf), /^#9 object_used: Bram tries/);
  assert.equal(hookLine({ hook: "secret_revealed", event_id: 3, payload: { secret_id: "s1" } }), "#3 secret_revealed");
});

test("open choice: prompt, options, who may answer", () => {
  const oc = { choice_id: "wren-fate", prompt: "What now?", options: [{ id: "free", label: "Free her" }, { id: "leave", label: "Leave" }], for_actor_ids: ["bram"] };
  assert.equal(choiceModel(oc, "bram").canAnswer, true);
  assert.equal(choiceModel(oc, "talia").canAnswer, false);
  assert.equal(choiceModel({ ...oc, for_actor_ids: [] }, "talia").canAnswer, true);
  assert.equal(choiceModel(null, "bram"), null);
  assert.deepEqual(chooseIntent("bram", "wren-fate", "free"), { type: "choose", actor_id: "bram", choice_id: "wren-fate", option_id: "free" });
});

test("lobby seats and token", () => {
  const prefabs = [{ id: "bram", name: "Bram" }, { id: "talia", name: "Talia" }, { id: "aldric", name: "Aldric" }];
  const seats = defaultSeats(prefabs, 3);
  assert.deepEqual(seats.map((s) => s.seat), ["human", "ai", "ai"]);
  const settings = { min_party: 1, max_party: 3 };
  assert.deepEqual(seatProblems(seats, settings, prefabs.map((p) => p.id)), []);
  assert.ok(seatProblems([...seats, ...seats], settings, ["bram"]).length > 0);
  assert.ok(seatProblems([{ seat_id: "x", prefab_id: "bram", seat: "ai" }], settings, ["bram"]).some((e) => /human/.test(e)));
  assert.equal(readToken("#token=abcdefghijklmnopqrstuvwxyz0123456789-_ABCDE"), "abcdefghijklmnopqrstuvwxyz0123456789-_ABCDE");
  assert.equal(readToken("#token=short"), null);
});

test("dm client: no innerHTML, no inline styles, chronicle mount and dm:event seam", () => {
  for (const f of ["dm.js", "dm-map.js", "dm-model.js", "dm-crisis.js"]) {
    const src = readFileSync(new URL(`../dm/${f}`, import.meta.url), "utf8");
    assert.doesNotMatch(src, /innerHTML|outerHTML|insertAdjacentHTML/, f);
    assert.doesNotMatch(src, /\.style\b/, f);
    assert.doesNotMatch(src, /setAttribute\(\s*["']style["']/, f);
  }
  const html = readFileSync(new URL("../dm/index.html", import.meta.url), "utf8");
  assert.match(html, /<section id="dm-chronicle" data-owner="dm-swarm"/);
  assert.match(readFileSync(new URL("../dm/dm.js", import.meta.url), "utf8"), /new CustomEvent\("dm:event"/);
});

test("crisis panel model: decision, retreat order, outcome, no director", () => {
  const base = { party_status: "near_wipe", decision: null, retreat: null, outcome: null };
  const nameOf = (id) => ({ talia: "Talia" })[id] || id;
  assert.equal(crisisModel(null), null);
  assert.equal(playPaused(null), false);
  assert.equal(playPaused(base), false);
  assert.deepEqual(crisisModel(base).buttons.map((b) => b.option), ["give_up"]);
  const decision = { id: "crisis-1", triggers: [{ kind: "ally_dead", actor_id: "talia" }], options: ["continue", "retreat", "give_up", "toString"], can_answer: false, waiting_on: ["talia"] };
  const open = { ...base, decision };
  const m = crisisModel(open, nameOf);
  assert.equal(playPaused(open), true);
  assert.equal(m.decisionId, "crisis-1");
  assert.deepEqual(m.lines, ["Party status: near wipe", "Talia has died.", "Waiting for: Talia"]);
  assert.deepEqual(m.buttons.map((b) => [b.option, b.enabled]), [["continue", false], ["retreat", false], ["give_up", true]]);
  const held = crisisModel({ ...base, retreat: { can_leave_now: false, next_intent: null } });
  assert.match(held.lines[1], /when this fight ends/);
  const intent = { type: "retreat", actor_id: "bram", exit_id: "stair-up" };
  assert.deepEqual(crisisModel({ ...base, retreat: { can_leave_now: true, next_intent: intent } }).buttons[0].intent, intent);
  const over = { ...base, outcome: { outcome: "gave_up" } };
  assert.equal(playPaused(over), true);
  assert.match(crisisModel(over).lines[1], /unfinished/);
  assert.deepEqual(crisisModel(over).buttons, []);
  assert.equal(crisisModel({ ...base, outcome: { outcome: "constructor" } }).lines[1], "The run is over.");
});
