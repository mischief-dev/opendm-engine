import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  DEFAULT_LIMITS,
  MAX_IMPORT_BYTES,
  XP_TABLE_2024,
  addPartyMember,
  adjustRoomMonster,
  buildLaunchPayload,
  builderStateFromDraft,
  computeLocalBudget,
  createBuilderState,
  exportFilename,
  monsterQueryString,
  removePartyMember,
  roomCombatantCount,
  setBuilderMode,
  validateImportedJsonText,
  validateShortRestPlan,
} from "../tabletop/builder-model.js";
import { STATUSES, statusText, validateState } from "../tabletop/tabletop-model.js";

function sampleCatalog() {
  const mkPreset = (id, label, cls) => ({
    id,
    label,
    core: true,
    class: cls,
    default_spec: { name: label, class: cls, level: 5 },
    specs_by_level: Object.fromEntries(
      Array.from({ length: 10 }, (_, i) => [String(i + 1), { name: label, class: cls, level: i + 1 }]),
    ),
  });
  return {
    limits: { ...DEFAULT_LIMITS },
    xp_table: XP_TABLE_2024,
    presets: [
      mkPreset("fighter", "Aldric Vance", "fighter"),
      mkPreset("wizard-evoker", "Lyra Starweave", "wizard"),
      mkPreset("cleric-life", "Dorian Dawnshield", "cleric"),
    ],
  };
}

test("builder state enforces party size, room mode, and #21 combatant caps", () => {
  const cat = sampleCatalog();
  let st = createBuilderState(cat);
  assert.equal(st.party.length, 2);
  assert.equal(st.rooms.length, 1);

  // Add up to 6 PCs, then refuse 7th.
  for (let i = 0; i < 4; i++) {
    const r = addPartyMember(st, cat.presets[0], 5);
    assert.equal(r.ok, true);
    st = r.state;
  }
  assert.equal(st.party.length, 6);
  assert.equal(addPartyMember(st, cat.presets[0], 5).ok, false);

  // Switch to 3-room dungeon and back.
  st = setBuilderMode(st, "dungeon");
  assert.equal(st.rooms.length, 3);
  st = setBuilderMode(st, "encounter");
  assert.equal(st.rooms.length, 1);

  // Add 12 enemies -> 6 PCs + 12 enemies = 18 combatants (exact cap).
  const ghoul = { slug: "ghoul", name: "Ghoul", cr: 1, xp: 200, coverage: "full" };
  for (let i = 0; i < 12; i++) {
    const r = adjustRoomMonster(st, ghoul, 1);
    assert.equal(r.ok, true);
    st = r.state;
  }
  assert.equal(roomCombatantCount(st, 0), 18);
  // 13th enemy refused.
  assert.equal(adjustRoomMonster(st, ghoul, 1).ok, false);

  // Removing PCs stops at minimum 1.
  while (st.party.length > 1) {
    const r = removePartyMember(st, st.party.length - 1);
    assert.equal(r.ok, true);
    st = r.state;
  }
  assert.equal(removePartyMember(st, 0).ok, false);
});

test("2024 XP budget math and monster query string builder", () => {
  const b = computeLocalBudget([5, 5, 5, 5], [{ monster: "ghoul", count: 2, xp: 200 }, { monster: "ghast", count: 1, xp: 450 }]);
  assert.deepEqual(b.party_xp_thresholds, { low: 2000, moderate: 3000, high: 4400 });
  assert.equal(b.encounter_xp, 850);
  assert.equal(b.difficulty, "trivial");
  assert.equal(b.combatant_count, 7);

  const highB = computeLocalBudget([1], [{ monster: "goblin-warrior", count: 2, xp: 50 }]);
  assert.equal(highB.difficulty, "high");
  const deadlyB = computeLocalBudget([1], [{ monster: "ghoul", count: 1, xp: 200 }]);
  assert.equal(deadlyB.difficulty, "deadly");

  const qs = monsterQueryString({ q: "goblin", cr_min: "0.25", cr_max: "2", type: "humanoid", coverage: "full", limit: 25, offset: 50 });
  assert.match(qs, /q=goblin/);
  assert.match(qs, /cr_min=0\.25/);
  assert.match(qs, /coverage=full/);
  assert.match(qs, /limit=25/);
  assert.match(qs, /offset=50/);
});

test("buildLaunchPayload and validateShortRestPlan", () => {
  const cat = sampleCatalog();
  let st = createBuilderState(cat);
  assert.equal(buildLaunchPayload(st).ok, false); // 0 enemies
  st = adjustRoomMonster(st, { slug: "ghoul", name: "Ghoul", cr: 1, xp: 200, coverage: "full" }, 2).state;
  const built = buildLaunchPayload(st);
  assert.equal(built.ok, true);
  assert.equal(built.payload.mode, "encounter");
  assert.equal(built.payload.rooms[0].enemies[0].count, 2);

  const partySummary = {
    "pc-lyra": { name: "Lyra", level: 5, hit_dice: { die: 6, max: 5, remaining: 3 } },
  };
  assert.equal(validateShortRestPlan(partySummary, { "pc-lyra": { hit_dice_to_spend: 2, arcane_recovery_slots: { "2": 1, "1": 1 } } }).ok, true);
  assert.equal(validateShortRestPlan(partySummary, { "pc-lyra": { hit_dice_to_spend: 4 } }).ok, false);
  assert.equal(validateShortRestPlan(partySummary, { "pc-lyra": { hit_dice_to_spend: 0, arcane_recovery_slots: { "3": 2 } } }).ok, false);
});

test("tabletop-model accepts builder and short_rest lifecycle states", () => {
  assert.equal(STATUSES.has("builder"), true);
  assert.equal(STATUSES.has("short_rest"), true);
  const base = {
    status: "builder",
    scenario: { id: "builder", name: "Custom Builder" },
    seat: null,
    features: { nl: false, save: false, out_trace: false, resume: false },
    decision: null,
    view: null,
    menu: [],
    log: [],
    log_next: 0,
    result: null,
    trace_written: false,
    checkpoint_written: false,
    pause_reason: null,
    notice: null,
    error: null,
  };
  assert.equal(validateState(base).ok, true);
  assert.match(statusText(base), /Builder/);
  assert.equal(validateState({ ...base, status: "short_rest" }).ok, true);
  assert.match(statusText({ ...base, status: "short_rest" }), /Short Rest/);
});

test("builder exportFilename, import pre-validation, and draft hydration (#133)", () => {
  assert.equal(exportFilename("Ashfall Keep!", "dungeon"), "ashfall-keep.dungeon.json");
  assert.equal(exportFilename("  ", "encounter"), "custom-encounter.scenario.json");
  assert.equal(exportFilename("../../../evil", "encounter"), "evil.scenario.json");

  assert.equal(validateImportedJsonText("").ok, false);
  assert.equal(validateImportedJsonText("{bad json").ok, false);
  assert.equal(validateImportedJsonText("[]").ok, false);
  assert.equal(validateImportedJsonText("42").ok, false);
  assert.equal(validateImportedJsonText('{"a":"' + "x".repeat(MAX_IMPORT_BYTES) + '"}').ok, false);
  const okJson = validateImportedJsonText('{"id":"x","party":[],"enemies":[]}');
  assert.equal(okJson.ok, true);
  assert.equal(okJson.data.id, "x");

  const cat = sampleCatalog();
  const draft = {
    mode: "dungeon",
    name: "Saved Vault",
    party: [
      { id: "pc-aldric", archetype: "fighter", spec: { name: "Aldric", class: "fighter", level: 3 }, validation: { valid: true } },
    ],
    rooms: [
      {
        id: "room-1",
        name: "Gate",
        map_preset: "pillared-crypt",
        width_ft: 50,
        height_ft: 35,
        bounds: { min_x: 0, min_y: 0, max_x: 45, max_y: 30 },
        terrain: { walls: [[20, 15]], difficult_terrain: [], cover: [] },
        max_rounds: 10,
        enemies: [{ monster: "goblin-warrior", name: "Goblin Warrior", cr: 0.25, xp: 50, coverage: "full", count: 2 }],
      },
      {
        id: "room-2",
        name: "Hall",
        map_preset: "open-hall",
        width_ft: 40,
        height_ft: 30,
        bounds: null,
        terrain: null,
        max_rounds: 12,
        enemies: [{ monster: "skeleton", name: "Skeleton", cr: 0.25, xp: 50, coverage: "full", count: 1 }],
      },
      {
        id: "room-3",
        name: "Sanctum",
        map_preset: "chokepoint-bridge",
        width_ft: 45,
        height_ft: 35,
        bounds: null,
        terrain: null,
        max_rounds: 15,
        enemies: [{ monster: "ghoul", name: "Ghoul", cr: 1, xp: 200, coverage: "full", count: 1 }],
      },
    ],
    play_as: "pc-aldric",
    party_agent: "heuristic-tactical",
    enemy_agent: "greedy",
    seed: 123,
    allow_short_rest: false,
  };
  const hydrated = builderStateFromDraft(draft, cat);
  assert.equal(hydrated.ok, true);
  assert.equal(hydrated.state.mode, "dungeon");
  assert.equal(hydrated.state.name, "Saved Vault");
  assert.equal(hydrated.state.play_as, "pc-aldric");
  assert.equal(hydrated.state.enemy_agent, "greedy");
  assert.equal(hydrated.state.seed, 123);
  assert.equal(hydrated.state.allow_short_rest, false);
  assert.deepEqual(hydrated.state.rooms[0].terrain.walls, [[20, 15]]);

  // Hydrated state round-trips cleanly back into buildLaunchPayload.
  const built = buildLaunchPayload(hydrated.state);
  assert.equal(built.ok, true);
  assert.equal(built.payload.mode, "dungeon");
  assert.equal(built.payload.rooms.length, 3);
  assert.deepEqual(built.payload.rooms[0].terrain.walls, [[20, 15]]);

  // Invalid play_as falls back safely to "party"; invalid draft fails closed.
  const fallbackSeat = builderStateFromDraft({ ...draft, play_as: "pc-missing" }, cat);
  assert.equal(fallbackSeat.ok, true);
  assert.equal(fallbackSeat.state.play_as, "party");
  assert.equal(builderStateFromDraft({ mode: "weird", party: [], rooms: [] }, cat).ok, false);
});

test("builder modules obey strict ADR 0001 CSP and stay off the Pages allowlist", () => {
  for (const name of ["builder-model.js", "builder-view.js"]) {
    const src = readFileSync(new URL(`../tabletop/${name}`, import.meta.url), "utf8");
    assert.doesNotMatch(src, /innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|new Function/, name);
    assert.doesNotMatch(src, /\.style\b/, name);
    assert.doesNotMatch(src, /setAttribute\(\s*["']style["']/, name);
    assert.doesNotMatch(src, /localStorage|sessionStorage|document\.cookie/, name);
    assert.doesNotMatch(src, /https?:\/\//, name);
  }
  const sites = readFileSync(new URL("../../scripts/site_files.py", import.meta.url), "utf8");
  assert.doesNotMatch(sites, /tabletop|builder-model|builder-view/);
});
