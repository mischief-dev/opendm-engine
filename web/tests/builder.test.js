import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  DEFAULT_LIMITS,
  DEFAULT_MAX_ROUNDS,
  MAX_IMPORT_BYTES,
  MAX_MAX_ROUNDS,
  MAX_PERSONA_NOTE_CHARS,
  MIN_MAX_ROUNDS,
  POINT_BUY_BUDGET,
  REACTION_POLICIES,
  REACTION_POLICY_LABELS,
  STANDARD_ARRAY,
  XP_TABLE_2024,
  abilityScoreDisplay,
  addPartyMember,
  addPcWeapon,
  adjustPointBuyScore,
  adjustRoomMonster,
  allowedDriverIds,
  applyPcBackground,
  applyPcBackgroundAsi,
  applyPcFightingStyle,
  applyPcSpecies,
  applyPcSubclass,
  assignStandardArrayScore,
  buildLaunchPayload,
  builderStateFromDraft,
  catalogLlmProfiles,
  catalogPersonas,
  computeLocalBudget,
  createBuilderState,
  driverChoices,
  driverLabel,
  effectiveRoomMaxRounds,
  exportFilename,
  isClassProficientWithArmor,
  isClassProficientWithShield,
  isClassProficientWithWeapon,
  isValidMaxRounds,
  monsterQueryString,
  pcClassOptions,
  personaLabel,
  pointBuyBudgetLabel,
  pointBuySpent,
  removePartyMember,
  removePcWeapon,
  roomCombatantCount,
  setBuilderMode,
  setDefaultMaxRounds,
  setPcAgent,
  setPcPersona,
  setPcAbilityMethod,
  setRoomMaxRounds,
  togglePcMastery,
  togglePcSpell,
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

test("PC Customize drawer model handles armor/weapons, masteries, species/background, abilities, and spells (#128)", () => {
  const richCatalog = {
    ...sampleCatalog(),
    character_options: {
      species: [
        { slug: "human", name: "Human", size: "Medium", size_options: ["Medium"], subspecies: [], extra_origin_feat: true },
        { slug: "elf", name: "Elf", size: "Medium", size_options: ["Medium"], subspecies: ["elven-lineage-drow", "elven-lineage-high-elf"], extra_origin_feat: false },
        { slug: "gnome", name: "Gnome", size: "Small", size_options: ["Small"], subspecies: ["gnomish-lineage-rock-gnome"], extra_origin_feat: false },
        { slug: "halfling", name: "Halfling", size: "Small", size_options: ["Small"], subspecies: [], extra_origin_feat: false },
        { slug: "tiefling", name: "Tiefling", size: "Medium", size_options: ["Medium", "Small"], subspecies: ["fiendish-legacy-infernal"], extra_origin_feat: false },
      ],
      backgrounds: [
        { slug: "soldier", name: "Soldier", ability_scores: ["con", "dex", "str"], feat: "savage-attacker" },
        { slug: "sage", name: "Sage", ability_scores: ["con", "int", "wis"], feat: "magic-initiate" },
      ],
      origin_feats: [
        { slug: "alert", name: "Alert" },
        { slug: "magic-initiate", name: "Magic Initiate" },
        { slug: "savage-attacker", name: "Savage Attacker" },
        { slug: "skilled", name: "Skilled" },
      ],
      fighting_styles: [
        { slug: "archery", name: "Archery" },
        { slug: "defense", name: "Defense" },
      ],
      classes: [
        {
          slug: "fighter",
          name: "Fighter",
          hit_die: 10,
          proficiencies: ["all-armor", "martial-weapons", "shields", "simple-weapons"],
          fighting_style_level: 1,
          weapon_mastery_by_level: { "1": 3, "5": 4 },
          spellcasting_by_level: {},
        },
        {
          slug: "rogue",
          name: "Rogue",
          hit_die: 8,
          proficiencies: ["light-armor", "simple-weapons", "rapiers", "shortswords"],
          fighting_style_level: null,
          weapon_mastery_by_level: { "1": 2, "5": 2 },
          spellcasting_by_level: {},
        },
        {
          slug: "wizard",
          name: "Wizard",
          hit_die: 6,
          proficiencies: ["simple-weapons"],
          fighting_style_level: null,
          weapon_mastery_by_level: { "1": 0, "5": 0 },
          spellcasting_by_level: { "1": { cantrips: 3, prepared: 4, max_slot_level: 1 }, "5": { cantrips: 4, prepared: 9, max_slot_level: 3 } },
        },
      ],
      subclasses: [
        { slug: "champion", name: "Champion", class: "fighter", coverage: "full" },
        { slug: "evoker", name: "Evoker", class: "wizard", coverage: "full" },
      ],
      armors: [
        { slug: "leather-armor", name: "Leather Armor", armor_category: "light", ac_base: 11, dex_bonus: true },
        { slug: "plate-armor", name: "Plate Armor", armor_category: "heavy", ac_base: 18, dex_bonus: false },
      ],
      weapons: [
        { slug: "longsword", name: "Longsword", weapon_category: "martial", weapon_range: "melee", damage_dice: "1d8", mastery: "sap" },
        { slug: "rapier", name: "Rapier", weapon_category: "martial", weapon_range: "melee", damage_dice: "1d8", mastery: "vex" },
        { slug: "dagger", name: "Dagger", weapon_category: "simple", weapon_range: "melee", damage_dice: "1d4", mastery: "nick" },
      ],
      spells: [
        { slug: "fire-bolt", name: "Fire Bolt", level: 0, classes: ["wizard"], coverage: "full" },
        { slug: "ray-of-frost", name: "Ray of Frost", level: 0, classes: ["wizard"], coverage: "full" },
        { slug: "magic-missile", name: "Magic Missile", level: 1, classes: ["wizard"], coverage: "full" },
        { slug: "fireball", name: "Fireball", level: 3, classes: ["wizard"], coverage: "full" },
      ],
    },
  };

  const fighterCls = richCatalog.character_options.classes[0];
  const rogueCls = richCatalog.character_options.classes[1];
  const wizardCls = richCatalog.character_options.classes[2];
  assert.equal(isClassProficientWithArmor(fighterCls, "heavy"), true);
  assert.equal(isClassProficientWithArmor(rogueCls, "heavy"), false);
  assert.equal(isClassProficientWithArmor(rogueCls, "light"), true);
  assert.equal(isClassProficientWithShield(fighterCls), true);
  assert.equal(isClassProficientWithShield(wizardCls), false);
  assert.equal(isClassProficientWithWeapon(rogueCls, richCatalog.character_options.weapons[1]), true); // rapier
  assert.equal(isClassProficientWithWeapon(rogueCls, richCatalog.character_options.weapons[0]), false); // longsword

  // Species & background transitions keep specs 2024-legal.
  let fighter = {
    name: "Aldric",
    class: "fighter",
    subclass: "champion",
    level: 5,
    species: "human",
    subspecies: null,
    size: "Medium",
    background: "soldier",
    background_asi: { str: 2, con: 1 },
    origin_feat: "savage-attacker",
    extra_origin_feat: "alert",
    fighting_style: "defense",
    ability_method: "point_buy",
    base_abilities: { str: 15, dex: 14, con: 14, int: 8, wis: 12, cha: 8 },
    equipment: { armor: "plate-armor", shield: false, weapons: ["longsword"] },
    weapon_mastery_weapons: ["longsword"],
  };
  fighter = applyPcSpecies(fighter, "elf", null, richCatalog);
  assert.equal(fighter.species, "elf");
  assert.equal(fighter.subspecies, "elven-lineage-drow");
  assert.equal(fighter.size, "Medium");
  assert.equal("extra_origin_feat" in fighter, false);
  // Conflicting sizes update to a legal size for the target species (#128 MF1).
  let gnomePc = applyPcSpecies(fighter, "gnome", null, richCatalog);
  assert.equal(gnomePc.size, "Small");
  assert.equal(gnomePc.subspecies, "gnomish-lineage-rock-gnome");
  let halflingPc = applyPcSpecies(fighter, "halfling", null, richCatalog);
  assert.equal(halflingPc.size, "Small");
  assert.equal(halflingPc.subspecies, null);
  // Small preset -> Medium-only species (Elf) switches cleanly to Medium.
  let halflingToElf = applyPcSpecies(halflingPc, "elf", null, richCatalog);
  assert.equal(halflingToElf.size, "Medium");
  // Multi-size species (Tiefling) preserves current legal size and allows explicit override.
  let smallTiefling = applyPcSpecies(halflingPc, "tiefling", null, richCatalog);
  assert.equal(smallTiefling.size, "Small");
  let medTiefling = applyPcSpecies(smallTiefling, "tiefling", null, richCatalog, "Medium");
  assert.equal(medTiefling.size, "Medium");
  fighter = applyPcSpecies(fighter, "human", null, richCatalog);
  assert.equal(fighter.subspecies, null);
  assert.equal(fighter.size, "Medium");
  assert.ok(fighter.extra_origin_feat && fighter.extra_origin_feat !== fighter.origin_feat);

  fighter = applyPcBackground(fighter, "sage", richCatalog);
  assert.equal(fighter.origin_feat, "magic-initiate");
  assert.deepEqual(Object.keys(fighter.background_asi).sort(), ["con", "int"]);
  fighter = applyPcBackgroundAsi(fighter, "1-1-1", null, null, ["con", "int", "wis"]);
  assert.deepEqual(fighter.background_asi, { con: 1, int: 1, wis: 1 });
  fighter = applyPcBackgroundAsi(fighter, "2-1", "wis", "con", ["con", "int", "wis"]);
  assert.deepEqual(fighter.background_asi, { wis: 2, con: 1 });

  fighter = applyPcSubclass(fighter, "champion");
  fighter = applyPcFightingStyle(fighter, "archery");
  assert.equal(fighter.fighting_style, "archery");

  // Weapons & masteries respect dedup, removal sync, and mastery limits.
  assert.equal(addPcWeapon(fighter, "longsword").ok, false);
  const added = addPcWeapon(fighter, "dagger");
  assert.equal(added.ok, true);
  fighter = added.spec;
  assert.deepEqual(fighter.equipment.weapons, ["longsword", "dagger"]);
  const m1 = togglePcMastery(fighter, "dagger", 1);
  assert.equal(m1.ok, false); // already at 1/1
  const m2 = togglePcMastery(fighter, "dagger", 2);
  assert.equal(m2.ok, true);
  assert.deepEqual(m2.spec.weapon_mastery_weapons, ["longsword", "dagger"]);
  const removed = removePcWeapon(m2.spec, "dagger");
  assert.deepEqual(removed.spec.equipment.weapons, ["longsword"]);
  assert.deepEqual(removed.spec.weapon_mastery_weapons, ["longsword"]);

  // Ability score point-buy and standard-array swap.
  assert.equal(pointBuySpent(fighter.base_abilities).spent, POINT_BUY_BUDGET);
  assert.equal(adjustPointBuyScore(fighter, "int", 1).ok, false); // over 27 pts
  const dec = adjustPointBuyScore(fighter, "wis", -1);
  assert.equal(dec.ok, true);
  assert.equal(pointBuySpent(dec.spec.base_abilities).remaining, 1);
  let sa = setPcAbilityMethod(fighter, "standard_array");
  assert.deepEqual(Object.values(sa.base_abilities).sort((a, b) => b - a), STANDARD_ARRAY);
  const prevDex = sa.base_abilities.dex;
  sa = assignStandardArrayScore(sa, "int", prevDex);
  assert.equal(sa.base_abilities.int, prevDex);
  assert.deepEqual(Object.values(sa.base_abilities).sort((a, b) => b - a), STANDARD_ARRAY);

  // Class options & spell toggles respect limits.
  let wiz = { class: "wizard", level: 1, cantrips: ["fire-bolt"], prepared_spells: ["magic-missile"] };
  const wizOpts = pcClassOptions(wiz, richCatalog);
  assert.equal(wizOpts.canPickFightingStyle, false);
  assert.equal(wizOpts.spellLimits.max_slot_level, 1);
  assert.deepEqual(wizOpts.classLeveledSpells.map((s) => s.slug), ["magic-missile"]);
  const spAdd = togglePcSpell(wiz, "ray-of-frost", true, 1);
  assert.equal(spAdd.ok, false); // cap 1
  const spAddOk = togglePcSpell(wiz, "ray-of-frost", true, 3);
  assert.equal(spAddOk.ok, true);
  assert.deepEqual(spAddOk.spec.cantrips, ["fire-bolt", "ray-of-frost"]);
  const spRem = togglePcSpell(spAddOk.spec, "fire-bolt", true, 3);
  assert.deepEqual(spRem.spec.cantrips, ["ray-of-frost"]);
});

test("builder human_reactions defaults to manual, validates, emits in launch payload, and hydrates (#159)", () => {
  assert.deepEqual(REACTION_POLICIES, ["manual", "conserve", "auto", "none"]);
  for (const pol of REACTION_POLICIES) {
    assert.equal(typeof REACTION_POLICY_LABELS[pol], "string");
    assert.ok(REACTION_POLICY_LABELS[pol].length > 0);
  }
  const cat = sampleCatalog();
  let st = createBuilderState(cat);
  assert.equal(st.human_reactions, "manual");
  st = adjustRoomMonster(st, { slug: "goblin-warrior", name: "Goblin Warrior", cr: 0.25, xp: 50, coverage: "full" }, 1).state;

  // Valid policies emit cleanly in launch payload.
  for (const pol of REACTION_POLICIES) {
    st.human_reactions = pol;
    const built = buildLaunchPayload(st);
    assert.equal(built.ok, true, pol);
    assert.equal(built.payload.human_reactions, pol);
  }

  // Invalid policy fails closed locally.
  st.human_reactions = "sometimes";
  const bad = buildLaunchPayload(st);
  assert.equal(bad.ok, false);
  assert.match(bad.errors.join(" "), /reaction policy/i);

  // Draft hydration keeps valid human_reactions and falls back to manual on missing/invalid values.
  st.human_reactions = "conserve";
  const validPayload = buildLaunchPayload(st).payload;
  const hydrated = builderStateFromDraft(validPayload, cat);
  assert.equal(hydrated.ok, true);
  assert.equal(hydrated.state.human_reactions, "conserve");

  const fallbackDraft = { ...validPayload, human_reactions: "bogus" };
  assert.equal(builderStateFromDraft(fallbackDraft, cat).state.human_reactions, "manual");
  const missingDraft = { ...validPayload };
  delete missingDraft.human_reactions;
  assert.equal(builderStateFromDraft(missingDraft, cat).state.human_reactions, "manual");
});

test("builder dungeon-default and per-room max_rounds validate, emit, and hydrate cleanly (#164)", () => {
  assert.equal(MIN_MAX_ROUNDS, 1);
  assert.equal(MAX_MAX_ROUNDS, 50);
  assert.equal(DEFAULT_MAX_ROUNDS, 12);
  assert.equal(isValidMaxRounds(1), true);
  assert.equal(isValidMaxRounds(50), true);
  assert.equal(isValidMaxRounds(0), false);
  assert.equal(isValidMaxRounds(51), false);
  assert.equal(isValidMaxRounds(12.5), false);
  assert.equal(isValidMaxRounds("12"), false);
  assert.equal(isValidMaxRounds(true), false);

  const cat = sampleCatalog();
  const goblin = { slug: "goblin-warrior", name: "Goblin Warrior", cr: 0.25, xp: 50, coverage: "full" };
  let st = setBuilderMode(createBuilderState(cat), "dungeon");
  assert.equal(st.max_rounds, 12);
  for (let i = 0; i < 3; i++) {
    st.activeRoom = i;
    st = adjustRoomMonster(st, goblin, 1).state;
    assert.equal(st.rooms[i].max_rounds, null);
    assert.equal(effectiveRoomMaxRounds(st, st.rooms[i]), 12);
  }

  // Setting dungeon-level default updates effective cap for all un-overridden rooms.
  const defRes = setDefaultMaxRounds(st, "20");
  assert.equal(defRes.ok, true);
  st = defRes.state;
  assert.equal(st.max_rounds, 20);
  assert.equal(effectiveRoomMaxRounds(st, st.rooms[0]), 20);
  assert.equal(effectiveRoomMaxRounds(st, st.rooms[1]), 20);
  assert.equal(effectiveRoomMaxRounds(st, st.rooms[2]), 20);

  // Per-room override wins for room 1; blank clears back to default.
  const r0 = setRoomMaxRounds(st, 0, "30");
  assert.equal(r0.ok, true);
  st = r0.state;
  assert.equal(st.rooms[0].max_rounds, 30);
  assert.equal(effectiveRoomMaxRounds(st, st.rooms[0]), 30);
  assert.equal(effectiveRoomMaxRounds(st, st.rooms[1]), 20);

  const built = buildLaunchPayload(st);
  assert.equal(built.ok, true);
  assert.equal(built.payload.max_rounds, 20);
  assert.equal(built.payload.rooms[0].max_rounds, 30);
  assert.equal("max_rounds" in built.payload.rooms[1], false);
  assert.equal("max_rounds" in built.payload.rooms[2], false);

  // Clearing room 1 override returns it to inheriting dungeon default.
  const cleared = setRoomMaxRounds(st, 0, "");
  assert.equal(cleared.ok, true);
  assert.equal(cleared.state.rooms[0].max_rounds, null);
  assert.equal(effectiveRoomMaxRounds(cleared.state, cleared.state.rooms[0]), 20);

  // Invalid values refused (0, 51, non-integer, negative).
  for (const bad of ["0", "51", "-5", "12.5", "abc", ""]) {
    assert.equal(setDefaultMaxRounds(st, bad).ok, false, `default=${bad}`);
  }
  for (const bad of ["0", "51", "-1", "3.5", "abc"]) {
    assert.equal(setRoomMaxRounds(st, 1, bad).ok, false, `room=${bad}`);
  }

  // buildLaunchPayload also refuses out-of-range mutated state.
  const badDefState = { ...st, max_rounds: 0 };
  assert.equal(buildLaunchPayload(badDefState).ok, false);
  const badRoomState = { ...st, rooms: st.rooms.map((r, i) => (i === 1 ? { ...r, max_rounds: 99 } : r)) };
  assert.equal(buildLaunchPayload(badRoomState).ok, false);

  // Round-trip hydration from server-normalized draft (rooms filled with resolved caps) keeps overrides distinct from default.
  const serverDraft = {
    ...built.payload,
    rooms: [
      { ...built.payload.rooms[0], max_rounds: 30 },
      { ...built.payload.rooms[1], max_rounds: 20 },
      { ...built.payload.rooms[2], max_rounds: 20 },
    ],
  };
  const hydrated = builderStateFromDraft(serverDraft, cat);
  assert.equal(hydrated.ok, true);
  assert.equal(hydrated.state.max_rounds, 20);
  assert.equal(hydrated.state.rooms[0].max_rounds, 30);
  assert.equal(hydrated.state.rooms[1].max_rounds, null);
  assert.equal(hydrated.state.rooms[2].max_rounds, null);
});

test("PC drawer ability score display distinguishes base vs final, labels point budget clearly, and disables + at 0 left (#157)", () => {
  // 27/27 spent (0 left): STR 15 (+2 bg, +2 L4 ASI -> 19), CON 14 (+1 bg -> 15), DEX 14 (no bonus -> 14), INT 8.
  const spec = {
    level: 5,
    ability_method: "point_buy",
    base_abilities: { str: 15, dex: 14, con: 14, int: 8, wis: 12, cha: 8 },
    background_asi: { str: 2, con: 1 },
    asi_choices: [{ level: 4, type: "asi", increases: { str: 2 } }],
  };
  const pbFull = pointBuySpent(spec.base_abilities);
  assert.equal(pbFull.spent, 27);
  assert.equal(pbFull.remaining, 0);
  assert.equal(pointBuyBudgetLabel(pbFull), "27/27 spent · 0 left");

  const strCell = abilityScoreDisplay(spec, "str", pbFull);
  assert.equal(strCell.base, 15);
  assert.equal(strCell.bgBonus, 2);
  assert.equal(strCell.asiBonus, 2);
  assert.equal(strCell.finalScore, 19);
  assert.equal(strCell.headerText, "STR (+4)");
  assert.equal(strCell.summaryText, "Base 15 → 19");
  assert.equal(strCell.canIncrease, false);
  assert.equal(strCell.canDecrease, true);

  // At L1, L4 ASI is not yet active -> Base 15 -> 17 (background +2 only).
  const strL1 = abilityScoreDisplay({ ...spec, level: 1 }, "str", pbFull);
  assert.equal(strL1.finalScore, 17);
  assert.equal(strL1.headerText, "STR (+2)");
  assert.equal(strL1.summaryText, "Base 15 → 17");

  // No bonus -> clearly labeled as Base without arrow.
  const dexCell = abilityScoreDisplay(spec, "dex", pbFull);
  assert.equal(dexCell.headerText, "DEX");
  assert.equal(dexCell.summaryText, "Base 14");
  assert.equal(dexCell.canIncrease, false);

  // At 0 points left, + is disabled for EVERY ability (even base 8).
  for (const ab of ["str", "dex", "con", "int", "wis", "cha"]) {
    assert.equal(abilityScoreDisplay(spec, ab, pbFull).canIncrease, false, `${ab} + must be disabled at 0 left`);
  }
  assert.equal(abilityScoreDisplay(spec, "int", pbFull).canDecrease, false, "base 8 - must be disabled");

  // With 1 point left (26/27 spent): 12->13 (costs 1) is enabled, while 14->15 (costs 2) stays disabled.
  const oneLeftSpec = { ...spec, base_abilities: { ...spec.base_abilities, wis: 11 } };
  const pbOne = pointBuySpent(oneLeftSpec.base_abilities);
  assert.equal(pbOne.remaining, 1);
  assert.equal(pointBuyBudgetLabel(pbOne), "26/27 spent · 1 left");
  assert.equal(abilityScoreDisplay(oneLeftSpec, "wis", pbOne).canIncrease, true);
  assert.equal(abilityScoreDisplay(oneLeftSpec, "int", pbOne).canIncrease, true);
  assert.equal(abilityScoreDisplay(oneLeftSpec, "dex", pbOne).canIncrease, false);

  // Layout CSS guards: single-row non-wrapping stepper and bounded select width so Shield never overlaps Armor.
  const css = readFileSync(new URL("../tabletop/tabletop.css", import.meta.url), "utf8");
  assert.match(css, /\.bld-ab-step\{[^}]*flex-wrap:nowrap/);
  assert.match(css, /\.bld-armor-row\{[^}]*flex-wrap:wrap/);
  assert.match(css, /\.bld-field \.bld-select[^{]*\{[^}]*width:100%/);
});

test("builder live LLM seat profiles, per-PC agent/persona/note validation, and draft hydration (#180)", () => {
  const cat = sampleCatalog();
  cat.character_options = {
    drivers: ["greedy", "heuristic-tactical", "random"],
    llm_profiles: [
      { id: "llm:rtx3060", label: "Local RTX 3060 (Qwen 2.5 7B)", provider: "openai-compat", model: "qwen2.5:7b", locality: "local" },
      { id: "bad-profile-no-prefix", label: "Ignored", provider: "openai", model: "gpt-4o", locality: "cloud" },
    ],
    personas: [
      { id: "", label: "Default (tactical)", summary: "Concise." },
      { id: "stoic-vanguard", label: "Stoic Vanguard", summary: "Protector." },
      { id: "arcane-scholar", label: "Arcane Scholar", summary: "Formal." },
    ],
  };

  assert.equal(catalogLlmProfiles(cat).length, 1);
  assert.equal(catalogLlmProfiles(cat)[0].id, "llm:rtx3060");
  assert.equal(catalogPersonas(cat).length, 3);
  assert.deepEqual(allowedDriverIds(cat), ["heuristic-tactical", "greedy", "random", "llm:rtx3060"]);
  assert.equal(driverLabel("llm:rtx3060", cat), "Local RTX 3060 (Qwen 2.5 7B)");
  assert.equal(personaLabel("arcane-scholar", cat), "Arcane Scholar");
  assert.ok(driverChoices(cat).some((c) => c.id === "llm:rtx3060" && c.kind === "llm" && c.locality === "local"));

  let st = createBuilderState(cat);
  st = adjustRoomMonster(st, { slug: "goblin-warrior", name: "Goblin Warrior", cr: 0.25, xp: 50, coverage: "full" }, 1).state;

  // Defaults omit agent/persona/persona_note from emitted party entries.
  const defaultBuilt = buildLaunchPayload(st);
  assert.equal(defaultBuilt.ok, true);
  assert.equal("agent" in defaultBuilt.payload.party[0], false);
  assert.equal("persona" in defaultBuilt.payload.party[0], false);

  // Assign per-PC LLM profile, persona, and voice note on PC 2.
  const agRes = setPcAgent(st, 1, "llm:rtx3060");
  assert.equal(agRes.ok, true);
  st = agRes.state;
  const perRes = setPcPersona(st, 1, "arcane-scholar", "Calls out AoE lines.");
  assert.equal(perRes.ok, true);
  st = perRes.state;

  // Reject unregistered profile IDs and oversize voice notes.
  assert.equal(setPcAgent(st, 1, "llm:unknown").ok, false);
  assert.equal(setPcAgent(st, 1, "openai:gpt-4o").ok, false);
  assert.equal(setPcPersona(st, 1, "bogus-persona").ok, false);
  assert.equal(setPcPersona(st, 1, "arcane-scholar", "x".repeat(MAX_PERSONA_NOTE_CHARS + 1)).ok, false);

  const built = buildLaunchPayload(st);
  assert.equal(built.ok, true);
  assert.equal(built.payload.party[1].agent, "llm:rtx3060");
  assert.equal(built.payload.party[1].persona, "arcane-scholar");
  assert.equal(built.payload.party[1].persona_note, "Calls out AoE lines.");

  // Draft hydration preserves registered LLM profiles & personas, and safely clamps when catalog lacks the profile.
  const hyd = builderStateFromDraft(built.payload, cat);
  assert.equal(hyd.ok, true);
  assert.equal(hyd.state.party[1].agent, "llm:rtx3060");
  assert.equal(hyd.state.party[1].persona, "arcane-scholar");
  assert.equal(hyd.state.party[1].persona_note, "Calls out AoE lines.");

  const offlineCat = sampleCatalog();
  const hydOffline = builderStateFromDraft(built.payload, offlineCat);
  assert.equal(hydOffline.ok, true);
  assert.equal(hydOffline.state.party[1].agent, "inherit");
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
