// #335: party class labels, the read-only character sheet, and the Short Rest party rows.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { hitDieExpectation, restHpPreview, restRowModel } from "../tabletop/builder-model.js";
import { boardModel, prettySlug, sheetAt, sheetSections, validateSheet, validateState } from "../tabletop/tabletop-model.js";

const SHEET = JSON.parse(readFileSync(new URL("./fixtures/sheet-aldric.json", import.meta.url), "utf8"));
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
    enemies: [{ id: "goblin-1", name: "Goblin Scout A", position: { x: 20, y: 0 }, alive: true, hp_band: "unharmed", conditions: [], effects: [] }],
    can_reroll: false,
    table_talk: [],
    recent_events: [],
    retry_feedback: null,
  };
}

const PARTY = {
  "pc-bram": { class: "Fighter", level: 1, subclass: null, label: "Fighter 1" },
  "pc-talia": { class: "Wizard", level: 1, subclass: null, label: "Wizard 1" },
};

function stateWith(partyInfo) {
  return {
    status: "awaiting_input",
    scenario: { id: "goblin-ambush", name: "Goblin Ambush" },
    seat: "pc-bram",
    features: { nl: false, save: false, out_trace: false, resume: false },
    decision: 1,
    view: view(),
    menu: [{ index: 1, category: "turn", label: "End turn", summary: "", intent: { type: "end_turn" }, meta: {} }],
    dungeon_progress: null,
    party_info: partyInfo,
    log: [],
    log_next: 0,
    result: null,
    error: null,
    notice: null,
    pause_reason: null,
  };
}

test("party_info is accepted when well formed and refused otherwise", () => {
  assert.equal(validateState(stateWith(PARTY)).ok, true);
  assert.equal(validateState(stateWith({})).ok, true);
  assert.equal(validateState(stateWith({ "pc-bram": { label: 3 } })).ok, false);
  assert.equal(validateState(stateWith([])).ok, false);
});

test("boardModel gives party rows a class subtitle and a sheet flag, never enemies", () => {
  const { roster } = boardModel(view(), PARTY);
  assert.equal(roster.get("pc-bram").subtitle, "Fighter 1");
  assert.equal(roster.get("pc-talia").hasSheet, true);
  assert.equal(roster.get("goblin-1").subtitle, null);
  assert.equal(roster.get("goblin-1").hasSheet, false);
  const bare = boardModel(view()).roster;
  assert.equal(bare.get("pc-bram").hasSheet, false, "no party_info (e.g. a DM seat): no sheets");
});

test("sheetAt opens a party token's sheet, and nothing else", () => {
  assert.equal(sheetAt(view(), PARTY, { x: 0, y: 15 }), "pc-talia");
  assert.equal(sheetAt(view(), PARTY, { x: 0, y: 0 }), "pc-bram");
  assert.equal(sheetAt(view(), PARTY, { x: 20, y: 0 }), null, "enemy square keeps normal targeting");
  assert.equal(sheetAt(view(), PARTY, { x: 5, y: 5 }), null, "empty square keeps normal movement");
  assert.equal(sheetAt(view(), {}, { x: 0, y: 15 }), null);
});

test("validateSheet accepts the server's sheet and refuses broken ones", () => {
  assert.deepEqual(validateSheet(SHEET), []);
  const bad = clone(SHEET);
  bad.abilities = bad.abilities.slice(0, 3);
  delete bad.weapons;
  assert.ok(validateSheet(bad).length >= 2);
  assert.ok(validateSheet(null).length);
});

test("sheetSections covers abilities, saves, skills, weapons, feats, spells, Magic Initiate and resources", () => {
  const secs = sheetSections(SHEET);
  const byTitle = Object.fromEntries(secs.map((s) => [s.title, s.rows]));
  for (const t of ["Overview", "Abilities and saves", "Skills", "Weapons and masteries", "Features, feats and traits", "Spells", "Conditions and resources"]) {
    assert.ok(byTitle[t], `missing section ${t}`);
  }
  assert.equal(byTitle.Overview.find((r) => r.label === "Class").value, "Paladin 1");
  assert.equal(byTitle["Abilities and saves"].length, 6);
  assert.match(byTitle["Abilities and saves"].find((r) => r.label === "CHA").value, /^15 \(\+2\) · save \+4 ●$/);
  assert.equal(byTitle.Skills.length, 18);
  assert.ok(byTitle["Weapons and masteries"].some((r) => r.label === "Longsword" && /mastery: Sap/.test(r.value)));
  const spells = byTitle.Spells;
  assert.equal(spells.find((r) => r.label === "Slots left").value, "L1: 1/2");
  const mi = spells.find((r) => r.label.startsWith("Magic Initiate"));
  assert.match(mi.label, /\(Cleric\)/);
  assert.match(mi.value, /cantrips: Guidance, Sacred Flame · spell: Healing Word · free: Healing Word 1\/Long Rest/);
  const res = byTitle["Conditions and resources"];
  assert.equal(res.find((r) => r.label === "Lay on Hands").value, "3/5 HP");
  assert.equal(res.find((r) => r.label === "Conditions").value, "Prone");
  assert.equal(prettySlug("fighter-second-wind"), "Fighter Second Wind");
});

test("an ally's sheet says live slots and resources show on their turn", () => {
  const ally = clone(SHEET);
  ally.live = "ally";
  ally.spellcasting.slots = null;
  ally.resources = { lay_on_hands: { remaining: null, max: 5 } };
  const rows = Object.fromEntries(sheetSections(ally).map((s) => [s.title, s.rows]));
  assert.equal(rows.Spells.find((r) => r.label === "Slots (max)").value, "L1: 2");
  assert.equal(rows["Conditions and resources"].find((r) => r.label === "Lay on Hands").value, "max 5 HP");
  assert.ok(rows["Conditions and resources"].some((r) => r.label === "Note"));
});

test("Hit Die expectation matches the engine's max(1, roll + CON)", () => {
  assert.equal(hitDieExpectation(10, 2), 7.5);
  assert.equal(hitDieExpectation(8, 0), 4.5);
  // d6 with CON -2: rolls 1..6 heal max(1, r-2) = 1,1,1,2,3,4 -> 12/6
  assert.equal(hitDieExpectation(6, -2), 2);
  const pc = { hp: 10, hp_max: 30, con_mod: 2, hit_dice: { die: 10, max: 5, remaining: 2 } };
  assert.equal(restHpPreview(pc, 0), 10);
  assert.equal(restHpPreview(pc, 1), 17);
  assert.equal(restHpPreview(pc, 9), 25, "capped at the Hit Dice left");
  assert.equal(restHpPreview({ ...pc, hp: 28 }, 2), 30, "capped at max HP");
});

test("restRowModel shows class, HP ratio, conditions, exhaustion, slots, resources and free casts", () => {
  const pc = {
    name: "Lyra", hp: 12, hp_max: 32, alive: true, con_mod: 2, exhaustion_level: 1,
    hit_dice: { die: 6, max: 5, remaining: 5 },
    slots: { 1: 1, 2: 0, 3: 2 }, slots_max: { 1: 4, 2: 3, 3: 2 },
    class_resources: {
      arcane_recovery: { remaining: 1, max: 1, recharge: "long_rest" },
      second_wind: { remaining: 0, max: 2, recharge: "short_rest_one" },
    },
    conditions: [{ condition: "conditions:poisoned" }],
    feat_free_casts: { cleric: { "healing-word": 0 } },
  };
  const row = restRowModel(pc, "Wizard 5 (Evoker)");
  assert.equal(row.label, "Wizard 5 (Evoker)");
  assert.equal(row.hpRatio, 12 / 32);
  assert.deepEqual(row.conditions, ["poisoned"]);
  assert.equal(row.exhaustion, 1);
  assert.equal(row.slots, "L1 1/4 · L2 0/3 · L3 2/2");
  const sw = row.resources.find((r) => r.name === "Second Wind");
  assert.equal(sw.text, "0/2 left (2 used) · Short Rest restores 1");
  assert.equal(sw.restores, true);
  assert.equal(row.resources.find((r) => r.name === "Arcane Recovery").restores, false);
  assert.deepEqual(row.freeCasts, ["Magic Initiate (cleric): healing word used · Long Rest"]);
  assert.match(row.perDie, /^≈5\.5 HP per die \(d6 \+2 CON, min 1\)$/);
});
