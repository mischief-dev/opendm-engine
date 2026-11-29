import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import test from "node:test";

import { bandMeter } from "../lib/board-view.js";
import {
  boardModel,
  clickAction,
  downloadName,
  finishActions,
  groupMenu,
  hasConsciousAbleAlly,
  HELP_DISABLED_REASON,
  isReplayHash,
  isSingleSeat,
  itemTargetsId,
  itemsTargeting,
  logKind,
  menuBody,
  menuItemDisabledReason,
  moveBodyFromInput,
  newLines,
  RECENT_FEED_DEFAULT_LIMIT,
  reachableSquares,
  readToken,
  recentActionsSinceLastTurn,
  reconcilePickedTarget,
  resolveClickNote,
  seatFallbackSummary,
  squareAt,
  statusText,
  turnKey,
  validateState,
} from "../tabletop/tabletop-model.js";

const TOKEN = "abcdefghijklmnopqrstuvwxyz0123456789-_ABCDE";
const clone = (v) => JSON.parse(JSON.stringify(v));

function view() {
  return {
    round: 1,
    scenario: { id: "goblin-ambush", name: "Goblin Ambush" },
    self: {
      id: "pc-bram", name: "Bram Ironhand", side: "party", kind: "pc", position: { x: 0, y: 0 }, hp: 12, hp_max: 12, temp_hp: 0, ac: 19,
      speed_ft: 30, movement_remaining_ft: 30, conditions: [], concentration: null, effects: [], heroic_inspiration: true,
      resources: { action: true, bonus_action: true, reaction: true, attacks_remaining: 0 }, slots: {}, death_saves: { successes: 0, failures: 0 },
    },
    allies: [{ id: "pc-talia", name: "Talia Spark", position: { x: 0, y: 15 }, hp: 8, hp_max: 8, ac: 12, alive: true, conditions: [], concentration: null, effects: [] }],
    enemies: [
      { id: "goblin-1", name: "Goblin Scout A", position: { x: 20, y: 0 }, alive: true, hp_band: "unharmed", conditions: [], effects: [] },
      { id: "goblin-2", name: "Goblin Scout B", position: { x: 25, y: 15 }, alive: true, hp_band: "bloodied", conditions: ["prone"], effects: [] },
    ],
    can_reroll: false,
    table_talk: [],
    recent_events: [],
    retry_feedback: null,
  };
}

function menu() {
  const items = [
    ["attack", "Attack Goblin Scout A with Shortbow (20 ft)", { type: "attack", actor_id: "pc-bram", target_id: "goblin-1", weapon: "shortbow" }],
    ["attack", "Attack Goblin Scout B with Shortbow (25 ft)", { type: "attack", actor_id: "pc-bram", target_id: "goblin-2", weapon: "shortbow" }],
    ["move", "Move to (15,0)", { type: "move", actor_id: "pc-bram", to: { x: 15, y: 0 } }],
    ["tactical", "Dodge", { type: "dodge", actor_id: "pc-bram" }],
    ["tactical", "Help for Talia Spark against Goblin Scout A", { type: "help", actor_id: "pc-bram", target_id: "goblin-1", ally_id: "pc-talia" }],
    ["turn", "End Turn", { type: "end_turn", actor_id: "pc-bram" }],
  ];
  return items.map(([category, label, intent], i) => ({ index: i + 1, category, label, summary: "", intent, meta: {} }));
}

function state(over = {}) {
  return {
    status: "awaiting_input",
    scenario: { id: "goblin-ambush", name: "Goblin Ambush" },
    seat: "pc-bram",
    features: { nl: false, save: true, out_trace: false, resume: false },
    decision: 3,
    view: view(),
    menu: menu(),
    log: [{ seq: 1, text: "=== start ===" }],
    log_next: 1,
    result: null,
    trace_written: false,
    checkpoint_written: false,
    pause_reason: null,
    notice: null,
    error: null,
    ...over,
  };
}

test("the launch token is read only from a well-formed fragment", () => {
  assert.equal(readToken(`#token=${TOKEN}`), TOKEN);
  for (const bad of ["", "#", "#token=", "#token=short", `#token=${TOKEN}&x=1`, `#tok=${TOKEN}`, `#token=${TOKEN}<script>`, `?token=${TOKEN}`]) {
    assert.equal(readToken(bad), null, bad);
  }
});

test("state validation accepts a good payload and fails closed on anything else", () => {
  assert.equal(validateState(state()).ok, true);
  assert.equal(validateState(state({ status: "running", decision: null, menu: [] })).ok, true);
  const bad = [
    null,
    [],
    state({ status: "hacked" }),
    state({ menu: "1" }),
    state({ menu: [{ ...menu()[0], index: 2 }] }),
    state({ menu: [{ ...menu()[0], category: "nuke" }] }),
    state({ menu: [{ ...menu()[0], intent: null }] }),
    state({ decision: "3" }),
    state({ log: [{ seq: "1", text: "x" }] }),
    state({ features: { nl: "yes", save: true, out_trace: false, resume: false } }),
    state({ menu: [] }),
    state({ view: null }),
    state({ error: { html: "<b>" } }),
  ];
  for (const raw of bad) assert.equal(validateState(raw).ok, false, JSON.stringify(raw)?.slice(0, 80));
  // An opponent row carrying exact HP or AC is a leak, so the whole state is refused.
  for (const key of ["hp", "ac", "hp_max"]) {
    const s = state();
    s.view.enemies[0][key] = 7;
    const got = validateState(s);
    assert.equal(got.ok, false, key);
    assert.equal(got.state, null);
  }
  const s = state();
  s.view.self.position = { x: "0", y: 0 };
  assert.equal(validateState(s).ok, false);
});

test("menu rendering groups by category in a fixed order and keeps the server's indices", () => {
  const groups = groupMenu(menu());
  assert.deepEqual(groups.map((g) => g.category), ["attack", "move", "tactical", "turn"]);
  assert.deepEqual(groups.map((g) => g.title), ["Attacks", "Movement", "Actions", "Turn"]);
  assert.deepEqual(groups.flatMap((g) => g.items.map((i) => i.index)), [1, 2, 3, 4, 5, 6]);
  assert.deepEqual(groupMenu([]), []);
  assert.deepEqual(menuBody(menu()[3], 9), { kind: "menu", index: 4, decision: 9 });
});

test("the board model hides opponent HP and AC and labels tokens uniquely", () => {
  const m = boardModel(view());
  assert.equal(m.frame.activeId, "pc-bram");
  const gob = m.roster.get("goblin-1");
  assert.equal(gob.hpMax, null);
  assert.equal(gob.ac, null);
  assert.equal(gob.side, "enemy");
  assert.equal(m.roster.get("pc-talia").hpMax, 8);
  const unit = m.frame.units.find((u) => u.id === "goblin-2");
  assert.equal(unit.hpBand, "bloodied");
  assert.equal(unit.hp, 0);
  assert.equal(new Set([...m.roster.values()].map((r) => r.label)).size, 4);
  // Playing the DM seat flips the sides.
  const dm = view();
  dm.self.side = "enemy";
  assert.equal(boardModel(dm).roster.get("goblin-1").side, "party");
  assert.deepEqual(bandMeter("bloodied"), { step: 8, ratio: 0.4, band: "mid" });
  assert.equal(bandMeter("defeated").step, 0);
  assert.equal(bandMeter("whatever").step, 0);
});

test("reachable squares respect remaining movement, prone crawling, and occupied squares", () => {
  const v = view();
  const b = boardModel(v).bounds;
  const reach = reachableSquares(v, b);
  const has = (x, y) => reach.some((r) => r.x === x && r.y === y);
  assert.ok(has(30, 30));
  assert.ok(has(-30, 0));
  assert.equal(has(35, 0), false);
  assert.equal(has(0, 0), false, "own square");
  assert.equal(has(20, 0), false, "occupied by a goblin");
  assert.equal(has(0, 15), false, "occupied by an ally");
  v.self.conditions = ["prone"];
  const crawl = reachableSquares(v, b);
  assert.ok(crawl.some((r) => r.x === 15 && r.y === 0));
  assert.equal(crawl.some((r) => r.x === 20 && r.y === 5), false);
  v.self.movement_remaining_ft = 5;
  assert.deepEqual(reachableSquares(v, b), []);
  const still = view();
  still.self.speed_ft = 0;
  assert.deepEqual(reachableSquares(still, b), []);
});

test("click-to-intent: empty reachable square moves, combatant opens target choices, else nothing is sent", () => {
  const v = view();
  const m = menu();
  const reach = reachableSquares(v, boardModel(v).bounds);
  assert.deepEqual(clickAction(v, m, squareAt(16.2, 3.9), reach), { type: "move", body: { kind: "move", x: 15, y: 0 } });
  const gob = clickAction(v, m, squareAt(21, 1), reach);
  assert.equal(gob.type, "targets");
  assert.equal(gob.id, "goblin-1");
  assert.deepEqual(gob.items.map((i) => i.index), [1, 5]);
  assert.equal(clickAction(v, m, { x: 0, y: 0 }, reach).type, "none");
  assert.equal(clickAction(v, m, { x: 0, y: 15 }, reach).type, "none");
  const far = clickAction(v, m, { x: 100, y: 100 }, reach);
  assert.equal(far.type, "none");
  assert.match(far.reason, /out of your movement/);
  assert.equal(clickAction(v, [], { x: 5, y: 0 }, reach).type, "none");
  // A defeated combatant's square is not a target.
  v.enemies[0].alive = false;
  assert.equal(clickAction(v, m, { x: 20, y: 0 }, reachableSquares(v, boardModel(v).bounds)).type, "move");
  assert.deepEqual(itemsTargeting(m, "pc-talia"), []);
  assert.deepEqual(squareAt(-0.1, 4.99), { x: -5, y: 0 });
});

test("typed moves are checked before anything is sent", () => {
  assert.deepEqual(moveBodyFromInput("15", " -5 ", 2), { ok: true, body: { kind: "move", x: 15, y: -5, decision: 2 } });
  for (const [x, y] of [["", "0"], ["7", "0"], ["1.5", "0"], ["abc", "0"], ["5", ""]]) {
    assert.equal(moveBodyFromInput(x, y, 1).ok, false, `${x},${y}`);
  }
});

test("log lines, download names, and status text", () => {
  assert.equal(logKind("  ! Rejected: Insufficient movement"), "violation");
  assert.equal(logKind('  [Talia Spark says]: "hi"'), "talk");
  assert.equal(logKind("  * Bram moves 15 ft."), "hook");
  assert.equal(logKind("--- Round 1 | Goblin ---"), "head");
  assert.equal(logKind("[Table Talk queued]"), "sys");
  assert.equal(logKind("Initiative: ..."), "plain");
  assert.deepEqual(newLines([{ seq: 3, text: "c" }, { seq: 1, text: "a" }, { seq: 2, text: "b" }], 1).map((l) => l.seq), [2, 3]);
  assert.equal(downloadName('attachment; filename="goblin-ambush-seed42.trace.json"'), "goblin-ambush-seed42.trace.json");
  assert.equal(downloadName('attachment; filename="../../x.sh"'), "srd-web.trace.json");
  assert.equal(downloadName(null), "srd-web.trace.json");
  assert.match(statusText(state()), /Your move: Bram/);
  assert.match(statusText(state({ status: "finished", result: { winner: "party" } })), /party wins/);
});

test("clickNote resolves moves, reports stopped moves, and clears on new turns (#83)", () => {
  const prev = state({ decision: 3 });
  const pending = { actorId: "pc-bram", from: { x: 0, y: 0 }, to: { x: 15, y: 0 } };

  // 1. Successful move on the same turn updates "Moving to…" to the resolved destination.
  const movedState = state({ decision: 4 });
  movedState.view.self.position = { x: 15, y: 0 };
  assert.equal(
    resolveClickNote({
      prevState: prev,
      nextState: movedState,
      currentNote: "Moving to (15, 0)…",
      pendingMove: pending,
      afterAction: true,
    }),
    "Moved to (15, 0).",
  );
  // Same check via structured state_diff.position_changes.
  assert.equal(
    resolveClickNote({
      prevState: prev,
      nextState: movedState,
      currentNote: "Moving to (15, 0)…",
      pendingMove: pending,
      actionOutcome: { state_diff: { position_changes: [{ id: "pc-bram", before: { x: 0, y: 0 }, after: { x: 15, y: 0 } }] } },
      afterAction: true,
    }),
    "Moved to (15, 0).",
  );

  // 2. Stopped move (e.g. OA drops mover; empty position_changes) shows stopped outcome instead of stale "Moving to…".
  const prevStop = state({ decision: 10 });
  prevStop.view.round = 3;
  prevStop.view.self.position = { x: 5, y: 15 };
  const stoppedState = state({ decision: 11 });
  stoppedState.view.round = 3;
  stoppedState.view.self.position = { x: 5, y: 15 };
  const stoppedNote = resolveClickNote({
    prevState: prevStop,
    nextState: stoppedState,
    currentNote: "Moving to (0, 10)…",
    pendingMove: { actorId: "pc-bram", from: { x: 5, y: 15 }, to: { x: 0, y: 10 } },
    actionOutcome: { state_diff: { position_changes: [] } },
    incomingLog: [{ seq: 20, text: "  * Bram Ironhand is dropped before getting away; the move ends at (5, 15)." }],
    afterAction: true,
  });
  assert.match(stoppedNote, /^Move stopped at \(5, 15\):/);
  assert.match(stoppedNote, /dropped before getting away/);

  // 3. New turn (next round or different active seat) clears any previous or pending move note.
  const nextRound = state({ decision: 12 });
  nextRound.view.round = 4;
  nextRound.view.self.position = { x: 5, y: 15 };
  assert.equal(turnKey(prevStop), "3:pc-bram");
  assert.equal(turnKey(nextRound), "4:pc-bram");
  assert.equal(
    resolveClickNote({
      prevState: prevStop,
      nextState: nextRound,
      currentNote: "Moving to (0, 10)…",
      pendingMove: { actorId: "pc-bram", from: { x: 5, y: 15 }, to: { x: 0, y: 10 } },
      afterAction: true,
    }),
    "",
  );
  const nextSeat = state({ decision: 13 });
  nextSeat.view.round = 3;
  nextSeat.view.self.id = "pc-talia";
  assert.equal(
    resolveClickNote({
      prevState: prevStop,
      nextState: nextSeat,
      currentNote: "Moved to (15, 0).",
      afterAction: true,
    }),
    "",
  );

  // 4. Subsequent non-move action, action error, and finished session all clear clickNote.
  assert.equal(
    resolveClickNote({
      prevState: movedState,
      nextState: state({ decision: 5 }),
      currentNote: "Moved to (15, 0).",
      afterAction: true,
    }),
    "",
  );
  assert.equal(
    resolveClickNote({
      prevState: prev,
      nextState: prev,
      currentNote: "Moving to (15, 0)…",
      pendingMove: pending,
      actionError: "Insufficient movement",
      afterAction: true,
    }),
    "",
  );
  assert.equal(
    resolveClickNote({
      prevState: prev,
      nextState: state({ status: "finished", decision: null, menu: [] }),
      currentNote: "Moved to (15, 0).",
    }),
    "",
  );
});

test("the tabletop is plain modules with no HTML injection or inline styles, and stays off the Pages allowlist", () => {
  const dir = new URL("../tabletop/", import.meta.url);
  const files = readdirSync(dir).filter((f) => f.endsWith(".js"));
  assert.deepEqual(files.sort(), ["builder-model.js", "builder-view.js", "feedback-model.js", "feedback-view.js", "narrator-view.js", "tabletop-model.js", "tabletop.js"]);
  for (const f of [...files.map((f) => new URL(f, dir)), new URL("../lib/board-view.js", import.meta.url)]) {
    const src = readFileSync(f, "utf8");
    assert.doesNotMatch(src, /innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|new Function/, f.pathname);
    assert.doesNotMatch(src, /\.style\b/, f.pathname);
    assert.doesNotMatch(src, /setAttribute\(\s*["']style["']/, f.pathname);
    assert.doesNotMatch(src, /localStorage|sessionStorage|document\.cookie/, f.pathname);
    assert.doesNotMatch(src, /https?:\/\/(?!creativecommons|www\.dndbeyond|www\.w3\.org\/2000\/svg)/, f.pathname);
  }
  const ui = readFileSync(new URL("tabletop.js", dir), "utf8");
  assert.match(ui, /authHeaders\(token\)/);
  assert.doesNotMatch(ui, /Authorization:/, "every call builds its headers through authHeaders()");
  assert.doesNotMatch(ui, /credentials: "omit"/, "every call picks its cookie policy through credentialsFor()");
  assert.match(ui, /history\.replaceState/);
  assert.match(ui, /from "\.\.\/lib\/board-view\.js"/);
  assert.match(ui, /from "\.\.\/lib\/replay-view\.js"/);
  assert.match(ui, /\/api\/restart/);
  assert.match(ui, /\/api\/builder\/edit/);
  assert.match(ui, /\/api\/builder\/export/);
  assert.match(ui, /#\/replay/);
  const sites = readFileSync(new URL("../../scripts/site_files.py", import.meta.url), "utf8");
  assert.doesNotMatch(sites, /tabletop/);
  assert.doesNotMatch(sites, /"web\/\*\*|"web\/\*"/);
});

test("unified finish-screen actions model works for single encounters and multi-room dungeons (#134)", () => {
  assert.equal(finishActions(null), null);
  assert.equal(finishActions(state({ status: "awaiting_input" })), null);
  assert.equal(finishActions(state({ status: "short_rest", decision: null, menu: [] })), null);
  assert.equal(validateState(state({ features: { nl: false, save: true, out_trace: false, resume: false, restart: true } })).ok, true);
  assert.equal(validateState(state({ features: { nl: false, save: true, out_trace: false, resume: false, restart: "yes" } })).ok, false);

  const enc = finishActions(state({
    status: "finished",
    decision: null,
    menu: [],
    features: { nl: false, save: false, out_trace: false, resume: false, restart: true },
    result: { winner: "party", rounds: 3, actions: 24, composite_score: 91.5 },
  }));
  assert.match(enc.title, /^Match finished · party wins$/);
  assert.equal(enc.summary, "3 rounds · 24 actions · Score 91.5");
  assert.deepEqual(enc.actions, [
    { id: "export", label: "Export trace", enabled: true },
    { id: "replay", label: "Replay", enabled: true },
    { id: "play_again", label: "Play again", enabled: true },
  ]);

  const dung = finishActions(state({
    status: "finished",
    decision: null,
    menu: [],
    trace_written: true,
    trace_autosaved: true,
    trace_path: "traces/20261128-210000-ashfall-keep-seed42.trace.json",
    features: { nl: false, save: false, out_trace: false, resume: false, restart: true },
    result: { winner: "party", rounds: 7, actions: 119, rooms_cleared: 3, total_rooms: 3, composite_score: 91.06 },
  }));
  assert.equal(dung.title, "Dungeon finished · party wins (3/3 rooms cleared)");
  assert.equal(
    dung.summary,
    "7 rounds · 119 actions · Score 91.06 · Trace auto-saved (traces/20261128-210000-ashfall-keep-seed42.trace.json)",
  );
  assert.deepEqual(dung.actions.map((a) => a.id), ["export", "replay", "play_again"]);
  assert.equal(validateState(state({ trace_autosaved: true, trace_path: "traces/x.trace.json" })).ok, true);
  assert.equal(validateState(state({ trace_autosaved: "yes" })).ok, false);
  assert.equal(validateState(state({ trace_path: 42 })).ok, false);

  const noRestart = finishActions(state({
    status: "finished",
    decision: null,
    menu: [],
    features: { nl: false, save: false, out_trace: false, resume: false, restart: false },
    result: { winner: "enemy", rounds: 2, actions: 10 },
  }));
  assert.equal(noRestart.actions.find((a) => a.id === "play_again").enabled, false);

  assert.equal(isReplayHash("#/replay"), true);
  assert.equal(isReplayHash("#/replay/"), true);
  assert.equal(isReplayHash(""), false);
  assert.equal(isReplayHash("#token=abc"), false);

  // Builder runs expose Edit & Rerun on the finish screen and validate edit_builder/save_build/build_written (#133).
  assert.equal(
    validateState(state({ features: { nl: false, save: false, out_trace: false, resume: false, edit_builder: true, save_build: true }, build_written: true })).ok,
    true,
  );
  assert.equal(
    validateState(state({ features: { nl: false, save: false, out_trace: false, resume: false, edit_builder: "yes" } })).ok,
    false,
  );
  assert.equal(validateState(state({ build_written: "yes" })).ok, false);

  const builderDone = finishActions(state({
    status: "finished",
    decision: null,
    menu: [],
    build_written: true,
    features: { nl: false, save: false, out_trace: false, resume: false, restart: true, edit_builder: true, save_build: true },
    result: { winner: "party", rounds: 2, actions: 14, composite_score: 88.0 },
  }));
  assert.match(builderDone.summary, /Build saved \(--save-build\)/);
  assert.deepEqual(builderDone.actions.map((a) => a.id), ["export", "replay", "play_again", "edit_builder"]);
  assert.equal(builderDone.actions.find((a) => a.id === "edit_builder").label, "Edit & Rerun");
  assert.equal(downloadName(null, "custom.dungeon.json"), "custom.dungeon.json");
});

test("validateState accepts and fail-closes on human_reactions and view.self.reaction_policy (#159)", () => {
  for (const pol of ["manual", "conserve", "auto", "none"]) {
    const s = state({ human_reactions: pol });
    s.view.self.reaction_policy = pol;
    assert.equal(validateState(s).ok, true, pol);
  }
  assert.equal(validateState(state({ human_reactions: "sometimes" })).ok, false);
  assert.equal(validateState(state({ human_reactions: 42 })).ok, false);
  const badSelf = state({ human_reactions: "manual" });
  badSelf.view.self.reaction_policy = "sometimes";
  assert.equal(validateState(badSelf).ok, false);
});

test("reconcilePickedTarget persists across actions and turns and clears on defeat, illegality, or session end (#166)", () => {
  // 1. Mid-turn Extra Attack: target stays selected while legal actions still target it.
  const midTurn = state({ decision: 2 });
  midTurn.view.self.resources = { action: false, bonus_action: true, reaction: true, attacks_remaining: 1, surge_action: false };
  assert.deepEqual(reconcilePickedTarget("goblin-1", midTurn), { id: "goblin-1", reason: null });
  assert.equal(itemTargetsId(midTurn.menu[0], "goblin-1"), true);
  assert.equal(itemTargetsId(midTurn.menu[1], "goblin-1"), false);
  assert.equal(itemTargetsId(midTurn.menu[4], "goblin-1"), true);

  // 2. End of turn (all attacks spent, only End turn / self-bonus left): target persists across End turn + running into next turn.
  const endOfTurn = state({
    decision: 3,
    menu: [
      { index: 1, category: "tactical", label: "Second Wind", summary: "Heal self", intent: { type: "class_feature", actor_id: "pc-bram", feature: "second_wind" }, meta: {} },
      { index: 2, category: "turn", label: "End turn", summary: "End", intent: { type: "end_turn", actor_id: "pc-bram" }, meta: {} },
    ],
  });
  endOfTurn.view.self.resources = { action: false, bonus_action: true, reaction: true, attacks_remaining: 0, surge_action: false };
  assert.deepEqual(reconcilePickedTarget("goblin-1", endOfTurn), { id: "goblin-1", reason: null });

  // While AI seats act (`status: "running"`), alive target persists.
  const aiTurn = state({ status: "running", decision: null, menu: [] });
  assert.deepEqual(reconcilePickedTarget("goblin-1", aiTurn), { id: "goblin-1", reason: null });

  // Next turn starts (`round: 2`, Action refreshed) and target is still legal -> persists.
  const nextTurn = state({ decision: 4 });
  nextTurn.view.round = 2;
  assert.deepEqual(reconcilePickedTarget("goblin-1", nextTurn), { id: "goblin-1", reason: null });

  // 3. Clears immediately on defeat (both on awaiting_input and during running).
  const defeated = state({ decision: 5, menu: [{ index: 1, category: "turn", label: "End turn", summary: "End", intent: { type: "end_turn", actor_id: "pc-bram" }, meta: {} }] });
  defeated.view.enemies[0].alive = false;
  defeated.view.self.resources = { action: false, bonus_action: false, reaction: true, attacks_remaining: 0, surge_action: false };
  assert.deepEqual(reconcilePickedTarget("goblin-1", defeated), { id: null, reason: "Goblin Scout A was defeated." });

  const defeatedRunning = state({ status: "running", decision: null, menu: [] });
  defeatedRunning.view.enemies[0].alive = false;
  assert.deepEqual(reconcilePickedTarget("goblin-1", defeatedRunning), { id: null, reason: "Goblin Scout A was defeated." });

  // 4. Clears on illegality: active seat has Action (or another valid target), but no legal action targets picked enemy.
  const outOfRange = state({
    decision: 6,
    menu: [{ index: 1, category: "turn", label: "End turn", summary: "End", intent: { type: "end_turn", actor_id: "pc-bram" }, meta: {} }],
  });
  assert.deepEqual(reconcilePickedTarget("goblin-1", outOfRange), { id: null, reason: "No legal action targets Goblin Scout A right now." });

  // Also clears when main action is spent, if a bonus action can target a different combatant while picked has no legal actions.
  const otherBonusTarget = state({
    decision: 7,
    menu: [
      { index: 1, category: "attack", label: "Offhand Dagger -> Goblin Scout B", summary: "Hit B", intent: { type: "attack", actor_id: "pc-bram", target_id: "goblin-2" }, meta: {} },
      { index: 2, category: "turn", label: "End turn", summary: "End", intent: { type: "end_turn", actor_id: "pc-bram" }, meta: {} },
    ],
  });
  otherBonusTarget.view.self.resources = { action: false, bonus_action: true, reaction: true, attacks_remaining: 0, surge_action: false };
  assert.deepEqual(reconcilePickedTarget("goblin-1", otherBonusTarget), { id: null, reason: "No legal action targets Goblin Scout A right now." });

  // 5. Clears on missing target (new room) or non-combat session status (short_rest, finished, builder, paused, error).
  const missingTarget = state({ decision: 8 });
  assert.deepEqual(reconcilePickedTarget("mon-old-room", missingTarget), { id: null, reason: null });
  for (const stName of ["short_rest", "finished", "builder", "paused", "error"]) {
    const nonCombat = state({ status: stName, decision: null, menu: [] });
    assert.deepEqual(reconcilePickedTarget("goblin-1", nonCombat), { id: null, reason: null }, stName);
  }
});

test("recentActionsSinceLastTurn surfaces other seats' actions newest-first for single-seat play (#168)", () => {
  assert.equal(isSingleSeat("pc-bram"), true);
  assert.equal(isSingleSeat("party"), false);
  assert.equal(isSingleSeat("dm"), false);
  assert.equal(isSingleSeat(""), false);
  assert.equal(isSingleSeat(null), false);

  const lines = [
    { seq: 1, text: "=== 5e 2024 (SRD 5.2) Interactive Play: Goblin Ambush (seed 42) ===" },
    { seq: 2, text: "--- Round 1 | Goblin Scout A (ai) ---" },
    { seq: 3, text: "  * Goblin Scout A moved to (15, 0)." },
    { seq: 4, text: "  * Goblin Scout A hit Talia Spark for 5 piercing damage." },
    { seq: 5, text: "--- Round 1 | Talia Spark (ai) ---" },
    { seq: 6, text: '  [Talia Spark says]: "Watch the flank!"' },
    { seq: 7, text: "  * Talia Spark cast Fire Bolt at Goblin Scout A (hit for 7 fire)." },
  ];

  // 1. Live while AI seats act before human's first turn (newest-first).
  const liveBeforeTurn = recentActionsSinceLastTurn(lines, {
    seat: "pc-bram",
    activeActorName: "Bram Ironhand",
  });
  assert.equal(liveBeforeTurn.singleSeat, true);
  assert.equal(liveBeforeTurn.total, 4);
  assert.equal(liveBeforeTurn.hiddenCount, 0);
  assert.deepEqual(
    liveBeforeTurn.visible.map((x) => `${x.round}:${x.actorName}:${x.kind}`),
    [
      "1:Talia Spark:hook",
      "1:Talia Spark:talk",
      "1:Goblin Scout A:hook",
      "1:Goblin Scout A:hook",
    ],
  );
  assert.equal(liveBeforeTurn.visible[0].text, "Talia Spark cast Fire Bolt at Goblin Scout A (hit for 7 fire).");

  // 2. When human's turn starts and human acts, feed stays stable showing the other seats' prior actions (not human's own).
  const duringHumanTurn = [
    ...lines,
    { seq: 8, text: "--- Round 1 | Bram Ironhand (human) ---" },
    { seq: 9, text: "  * Bram Ironhand moved to (10, 0)." },
    { seq: 10, text: "  * Bram Ironhand hit Goblin Scout A for 9 slashing damage." },
  ];
  const steady = recentActionsSinceLastTurn(duringHumanTurn, {
    seat: "pc-bram",
    activeActorName: "Bram Ironhand",
  });
  assert.equal(steady.total, 4);
  assert.ok(steady.items.every((x) => x.actorName !== "Bram Ironhand"));
  assert.equal(steady.visible[0].text, "Talia Spark cast Fire Bolt at Goblin Scout A (hit for 7 fire).");

  // 3. After human ends turn, other seats' new turns replace the window and collapse at RECENT_FEED_DEFAULT_LIMIT (4).
  const afterHumanTurn = [
    ...duringHumanTurn,
    { seq: 11, text: "--- Round 1 | Goblin Scout B (ai) ---" },
    { seq: 12, text: "  * Goblin Scout B moved to (20, 10)." },
    { seq: 13, text: "  * Goblin Scout B missed Bram Ironhand." },
    { seq: 14, text: "--- Round 2 | Goblin Scout A (ai) ---" },
    { seq: 15, text: "  * Goblin Scout A disengaged." },
    { seq: 16, text: "  * Goblin Scout A moved to (25, 0)." },
    { seq: 17, text: "--- Round 2 | Talia Spark (ai) ---" },
    { seq: 18, text: "  * Talia Spark cast Magic Missile on Goblin Scout A (10 force)." },
    { seq: 19, text: "--- Round 2 | Bram Ironhand (human) ---" },
  ];
  const collapsed = recentActionsSinceLastTurn(afterHumanTurn, {
    seat: "pc-bram",
    activeActorName: "Bram Ironhand",
    expanded: false,
  });
  assert.equal(collapsed.total, 5);
  assert.equal(collapsed.visible.length, RECENT_FEED_DEFAULT_LIMIT);
  assert.equal(collapsed.hiddenCount, 1);
  assert.equal(collapsed.visible[0].text, "Talia Spark cast Magic Missile on Goblin Scout A (10 force).");
  assert.equal(collapsed.visible[0].round, 2);

  const expanded = recentActionsSinceLastTurn(afterHumanTurn, {
    seat: "pc-bram",
    activeActorName: "Bram Ironhand",
    expanded: true,
  });
  assert.equal(expanded.visible.length, 5);
  assert.equal(expanded.hiddenCount, 0);
  assert.equal(expanded.visible[4].text, "Goblin Scout B moved to (20, 10).");

  // 4. Dungeon room transition banner resets the feed cleanly.
  const nextRoom = [
    ...afterHumanTurn,
    { seq: 20, text: "=== Room Cleared: Gatehouse -> Next: Barracks ===" },
    { seq: 21, text: "--- Round 1 | Hobgoblin Captain (ai) ---" },
    { seq: 22, text: "  * Hobgoblin Captain raised its shield." },
  ];
  const roomFeed = recentActionsSinceLastTurn(nextRoom, {
    seat: "pc-bram",
    activeActorName: "Bram Ironhand",
  });
  assert.equal(roomFeed.total, 1);
  assert.equal(roomFeed.visible[0].actorName, "Hobgoblin Captain");

  // 5. Fallback to view.recent_events when no turn headers exist yet (newest-first).
  const fallback = recentActionsSinceLastTurn([], {
    seat: "pc-bram",
    activeActorName: "Bram Ironhand",
    fallbackEvents: ["First event", "Second event"],
  });
  assert.deepEqual(fallback.visible.map((x) => x.text), ["Second event", "First event"]);

  // 6. Multi-seat party mode excludes all human turns and surfaces only non-human actions since last human turn.
  const partyLines = [
    { seq: 1, text: "--- Round 1 | Bram Ironhand (human) ---" },
    { seq: 2, text: "  * Bram Ironhand swung." },
    { seq: 3, text: "--- Round 1 | Goblin Scout A (ai) ---" },
    { seq: 4, text: "  * Goblin Scout A shot Talia Spark." },
    { seq: 5, text: "--- Round 1 | Talia Spark (human) ---" },
  ];
  const partyFeed = recentActionsSinceLastTurn(partyLines, {
    seat: "party",
    activeActorName: "Talia Spark",
  });
  assert.equal(partyFeed.singleSeat, false);
  assert.deepEqual(partyFeed.visible.map((x) => x.text), ["Goblin Scout A shot Talia Spark."]);

  // 7. Above-the-fold placement guard: recentBox sits in the right status panel right below `me` and above `roster`.
  const tabletopSrc = readFileSync(new URL("../tabletop/tabletop.js", import.meta.url), "utf8");
  assert.match(tabletopSrc, /const right = el\("div", \{ class: "rp-right" \}, \[\s*el\("h2", \{ class: "sec-h", text: "Status" \}\),\s*me,\s*recentBox,\s*roster,/);
});

test("validateState, statusText, and seatFallbackSummary handle live LLM seat_activity (#180)", () => {
  const thinkingState = state({
    status: "running",
    decision: null,
    menu: [],
    seat_activity: {
      thinking: { actor_id: "pc-talia", actor_name: "Talia Spark", profile_id: "llm:rtx3060", label: "Local RTX 3060" },
      fallbacks: [],
    },
  });
  assert.equal(validateState(thinkingState).ok, true);
  assert.equal(statusText(thinkingState), "Talia Spark (Local RTX 3060) is thinking…");
  assert.deepEqual(seatFallbackSummary(thinkingState), []);

  const fbState = state({
    seat_activity: {
      thinking: null,
      fallbacks: [
        {
          actor_id: "pc-talia",
          actor_name: "Talia Spark",
          profile_id: "llm:rtx3060",
          label: "Local RTX 3060",
          reason: "connection refused",
          count: 2,
        },
      ],
    },
  });
  assert.equal(validateState(fbState).ok, true);
  assert.deepEqual(seatFallbackSummary(fbState), [
    "Talia Spark (Local RTX 3060) used tactical fallback [2×]: connection refused",
  ]);

  // Malformed seat_activity fails closed.
  assert.equal(validateState(state({ seat_activity: "bad" })).ok, false);
  assert.equal(validateState(state({ seat_activity: { thinking: { actor_id: 123 } } })).ok, false);
  assert.equal(
    validateState(state({ seat_activity: { thinking: null, fallbacks: [{ actor_id: "x", count: 0 }] } })).ok,
    false,
  );
});

test("hasConsciousAbleAlly and menuItemDisabledReason disable Help against an enemy when no conscious ally can benefit (#177)", () => {
  const helpItem = {
    index: 4,
    category: "tactical",
    label: "Help against Ghoul A (grant Advantage)",
    summary: "Action; next ally attack against target has Advantage",
    intent: { type: "help", actor_id: "pc-bram", target_id: "ghoul-1" },
    meta: { action_kind: "help", target_id: "ghoul-1", ally_id: null },
  };
  const dodgeItem = {
    index: 5,
    category: "tactical",
    label: "Dodge",
    summary: "Dodge",
    intent: { type: "dodge", actor_id: "pc-bram" },
    meta: {},
  };

  // Conscious able ally present -> Help is enabled.
  const vHealthy = view();
  assert.equal(hasConsciousAbleAlly(vHealthy), true);
  assert.equal(menuItemDisabledReason(helpItem, vHealthy), null);

  // All allies downed at 0 HP -> Help disabled with tooltip reason; Dodge stays enabled.
  const vAllDown = view();
  vAllDown.allies[0].hp = 0;
  vAllDown.allies[0].conditions = ["unconscious"];
  assert.equal(hasConsciousAbleAlly(vAllDown), false);
  assert.equal(menuItemDisabledReason(helpItem, vAllDown), HELP_DISABLED_REASON);
  assert.equal(menuItemDisabledReason(dodgeItem, vAllDown), null);

  // Dead ally -> disabled.
  const vDead = view();
  vDead.allies[0].alive = false;
  vDead.allies[0].hp = 0;
  assert.equal(hasConsciousAbleAlly(vDead), false);
  assert.equal(menuItemDisabledReason(helpItem, vDead), HELP_DISABLED_REASON);

  // Ally alive with HP > 0 but Paralyzed / Stunned / Incapacitated / Petrified -> disabled.
  for (const cond of ["paralyzed", "stunned", "incapacitated", "petrified", "unconscious"]) {
    const vCond = view();
    vCond.allies[0].conditions = [cond];
    assert.equal(hasConsciousAbleAlly(vCond), false, cond);
    assert.equal(menuItemDisabledReason(helpItem, vCond), HELP_DISABLED_REASON, cond);
  }

  // Solo PC (no allies) -> disabled.
  const vSolo = view();
  vSolo.allies = [];
  assert.equal(hasConsciousAbleAlly(vSolo), false);
  assert.equal(menuItemDisabledReason(helpItem, vSolo), HELP_DISABLED_REASON);
});
