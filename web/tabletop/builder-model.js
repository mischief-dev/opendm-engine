/**
 * Pure state, XP budget, query-string, and validation logic for the
 * Custom Party & Encounter Builder in `bin/srd-web` (M6.4).
 *
 * Zero DOM; every function runs directly in Node tests (`web/tests/builder.test.js`).
 * The server remains authoritative on all rules, compilation, and `#21` caps.
 */

export const DEFAULT_LIMITS = {
  min_party_size: 1,
  max_party_size: 6,
  min_pc_level: 1,
  max_pc_level: 10,
  min_enemies_per_room: 1,
  max_enemies_per_room: 12,
  max_combatants_per_encounter: 18,
  max_dungeon_rooms: 3,
  min_map_ft: 20,
  max_map_ft: 120,
  max_walls: 200,
  max_difficult: 200,
  max_cover: 100,
};

/** Exact 5e 2024 (SRD 5.2) per-PC XP thresholds (levels 1-10, no 2014 multiplier). */
export const XP_TABLE_2024 = {
  1: { low: 50, moderate: 75, high: 100 },
  2: { low: 100, moderate: 150, high: 200 },
  3: { low: 150, moderate: 225, high: 400 },
  4: { low: 250, moderate: 375, high: 500 },
  5: { low: 500, moderate: 750, high: 1100 },
  6: { low: 600, moderate: 1000, high: 1400 },
  7: { low: 750, moderate: 1300, high: 1700 },
  8: { low: 1000, moderate: 1700, high: 2100 },
  9: { low: 1300, moderate: 2000, high: 2600 },
  10: { low: 1600, moderate: 2300, high: 3100 },
};

export const ALLOWED_DRIVERS = ["heuristic-tactical", "greedy", "random"];
export const MAX_PERSONA_NOTE_CHARS = 160;
const LLM_PROFILE_ID_RE = /^llm:[a-z0-9][a-z0-9_-]{0,31}$/;
const CONTROL_CHARS_RE = /[\u0000-\u001f\u007f]+/g;
const OFFLINE_DRIVER_LABELS = {
  "heuristic-tactical": "Heuristic Tactical (offline)",
  greedy: "Greedy (offline)",
  random: "Random (offline)",
};
const DEFAULT_PERSONA_ENTRY = { id: "", label: "Default (tactical)", summary: "" };
export const REACTION_POLICIES = ["manual", "conserve", "auto", "none"];
export const REACTION_POLICY_LABELS = {
  manual: "Manual (no auto Shield; OA/Parry stay on)",
  conserve: "Conserve (Shield on big hits, keep last slot)",
  auto: "Auto (Shield any turnable hit)",
  none: "None (disable all reactions)",
};
export const MAX_IMPORT_BYTES = 64 * 1024;
export const MIN_MAX_ROUNDS = 1;
export const MAX_MAX_ROUNDS = 50;
export const DEFAULT_MAX_ROUNDS = 12;

export const ABILITY_KEYS = ["str", "dex", "con", "int", "wis", "cha"];
export const STANDARD_ARRAY = [15, 14, 13, 12, 10, 8];
export const POINT_BUY_COSTS = { 8: 0, 9: 1, 10: 2, 11: 3, 12: 4, 13: 5, 14: 7, 15: 9 };
export const POINT_BUY_BUDGET = 27;

const clone = (v) => JSON.parse(JSON.stringify(v));

function sanitizePersonaNote(raw) {
  if (raw === null || raw === undefined) return "";
  return String(raw).replace(CONTROL_CHARS_RE, " ").trim();
}

/**
 * Extract validated server-configured LLM profiles from a catalog or builder state.
 * Only safe public metadata `{ id, label, provider, model, locality }` is retained.
 * @param {object | null | undefined} source
 * @returns {Array<{ id: string, label: string, provider: string, model: string, locality: "local" | "cloud" }>}
 */
export function catalogLlmProfiles(source) {
  const raw = Array.isArray(source?.llm_profiles)
    ? source.llm_profiles
    : Array.isArray(source?.character_options?.llm_profiles)
      ? source.character_options.llm_profiles
      : [];
  const seen = new Set();
  const out = [];
  for (const item of raw) {
    if (!item || typeof item !== "object" || Array.isArray(item)) continue;
    const id = typeof item.id === "string" ? item.id.trim() : "";
    if (!LLM_PROFILE_ID_RE.test(id) || seen.has(id)) continue;
    seen.add(id);
    const label = typeof item.label === "string" && item.label.trim() ? item.label.trim() : id;
    const provider = typeof item.provider === "string" ? item.provider.trim() : "";
    const model = typeof item.model === "string" ? item.model.trim() : "";
    const locality = item.locality === "local" ? "local" : "cloud";
    out.push({ id, label, provider, model, locality });
  }
  return out;
}

/**
 * Extract validated persona presets from a catalog or builder state.
 * Always includes the empty-id `"Default (tactical)"` entry.
 * @param {object | null | undefined} source
 * @returns {Array<{ id: string, label: string, summary: string }>}
 */
export function catalogPersonas(source) {
  const raw = Array.isArray(source?.personas)
    ? source.personas
    : Array.isArray(source?.character_options?.personas)
      ? source.character_options.personas
      : [];
  const seen = new Set();
  const out = [];
  for (const item of raw) {
    if (!item || typeof item !== "object" || Array.isArray(item)) continue;
    if (typeof item.id !== "string") continue;
    const id = item.id.trim();
    if (seen.has(id)) continue;
    seen.add(id);
    const label =
      typeof item.label === "string" && item.label.trim()
        ? item.label.trim()
        : id || DEFAULT_PERSONA_ENTRY.label;
    const summary = typeof item.summary === "string" ? item.summary.trim() : "";
    out.push({ id, label, summary });
  }
  if (!seen.has("")) {
    out.unshift({ ...DEFAULT_PERSONA_ENTRY });
  }
  return out;
}

/** Alias for `catalogPersonas(source)` for UI dropdowns and tests. */
export const personaChoices = catalogPersonas;

/**
 * Combined selectable driver list (offline drivers first, then server-configured LLM profiles).
 * @param {object | null | undefined} source
 * @returns {Array<{ id: string, label: string, kind: "offline" | "llm", locality?: "local" | "cloud" }>}
 */
export function driverChoices(source) {
  const offline = ALLOWED_DRIVERS.map((id) => ({
    id,
    label: OFFLINE_DRIVER_LABELS[id] || id,
    kind: "offline",
  }));
  const llm = catalogLlmProfiles(source).map((p) => ({
    id: p.id,
    label: `${p.label} [${p.locality === "local" ? "local LLM" : "cloud LLM"}]`,
    kind: "llm",
    locality: p.locality,
  }));
  return [...offline, ...llm];
}

/**
 * All allowed driver IDs for the current catalog or builder state
 * (offline drivers plus server-configured LLM profile IDs).
 * @param {object | null | undefined} source
 * @returns {string[]}
 */
export function allowedDriverIds(source) {
  return [...ALLOWED_DRIVERS, ...catalogLlmProfiles(source).map((p) => p.id)];
}

/** Human-friendly label for a driver ID (used in badges and summaries). */
export function driverLabel(driverId, source = null) {
  if (!driverId || driverId === "inherit") return "Inherit Party AI";
  if (Object.hasOwn(OFFLINE_DRIVER_LABELS, driverId)) return OFFLINE_DRIVER_LABELS[driverId];
  const prof = catalogLlmProfiles(source).find((p) => p.id === driverId);
  if (prof) return prof.label;
  return String(driverId);
}

/** Human-friendly label for a persona ID (used in badges and summaries). */
export function personaLabel(personaId, source = null) {
  const pid = typeof personaId === "string" ? personaId.trim() : "";
  const found = catalogPersonas(source).find((p) => p.id === pid);
  if (found) return found.label;
  return pid || DEFAULT_PERSONA_ENTRY.label;
}

function makeRoom(index) {
  return {
    id: `room-${index + 1}`,
    name: index === 0 ? "Room 1: Entrance" : index === 1 ? "Room 2: Guardroom" : "Room 3: Sanctum",
    map_preset: index === 0 ? "open-hall" : index === 1 ? "pillared-crypt" : "chokepoint-bridge",
    width_ft: 50,
    height_ft: 35,
    bounds: null,
    terrain: null,
    enemies: [],
    max_rounds: null,
  };
}

/** True iff `v` is an integer in [MIN_MAX_ROUNDS, MAX_MAX_ROUNDS] (1..50). */
export function isValidMaxRounds(v) {
  return typeof v === "number" && Number.isInteger(v) && v >= MIN_MAX_ROUNDS && v <= MAX_MAX_ROUNDS;
}

/** Effective round cap for a room: explicit room override > dungeon/table default > 12 (#164). */
export function effectiveRoomMaxRounds(bstate, room) {
  if (room && isValidMaxRounds(room.max_rounds)) return room.max_rounds;
  if (bstate && isValidMaxRounds(bstate.max_rounds)) return bstate.max_rounds;
  return DEFAULT_MAX_ROUNDS;
}

/**
 * Parse and apply the table/dungeon-level default `max_rounds` (integer 1..50, #164).
 * @returns {{ ok: true, error: null, state: object } | { ok: false, error: string, state: object }}
 */
export function setDefaultMaxRounds(bstate, rawValue) {
  const s = String(rawValue ?? "").trim();
  if (!/^\d+$/.test(s)) {
    return { ok: false, error: `Default max rounds must be an integer between ${MIN_MAX_ROUNDS} and ${MAX_MAX_ROUNDS}.`, state: bstate };
  }
  const n = Number(s);
  if (!isValidMaxRounds(n)) {
    return { ok: false, error: `Default max rounds must be an integer between ${MIN_MAX_ROUNDS} and ${MAX_MAX_ROUNDS}.`, state: bstate };
  }
  const next = clone(bstate);
  next.max_rounds = n;
  return { ok: true, error: null, state: next };
}

/**
 * Parse and apply a per-room `max_rounds` override (blank/null clears back to default; else integer 1..50, #164).
 * @returns {{ ok: true, error: null, state: object } | { ok: false, error: string, state: object }}
 */
export function setRoomMaxRounds(bstate, roomIndex, rawValue) {
  const idx = Number.isInteger(roomIndex) ? roomIndex : bstate.activeRoom;
  if (!Array.isArray(bstate.rooms) || idx < 0 || idx >= bstate.rooms.length) {
    return { ok: false, error: "Invalid room index.", state: bstate };
  }
  const s = rawValue === null || rawValue === undefined ? "" : String(rawValue).trim();
  if (s === "") {
    const next = clone(bstate);
    next.rooms[idx].max_rounds = null;
    return { ok: true, error: null, state: next };
  }
  if (!/^\d+$/.test(s)) {
    return { ok: false, error: `Room ${idx + 1} max rounds must be an integer between ${MIN_MAX_ROUNDS} and ${MAX_MAX_ROUNDS} (or blank for default).`, state: bstate };
  }
  const n = Number(s);
  if (!isValidMaxRounds(n)) {
    return { ok: false, error: `Room ${idx + 1} max rounds must be an integer between ${MIN_MAX_ROUNDS} and ${MAX_MAX_ROUNDS} (or blank for default).`, state: bstate };
  }
  const next = clone(bstate);
  next.rooms[idx].max_rounds = n;
  return { ok: true, error: null, state: next };
}

/**
 * Create an initial builder state seeded from `/api/builder/catalog`.
 * @param {object | null} catalog
 */
export function createBuilderState(catalog = null) {
  const limits = { ...DEFAULT_LIMITS, ...(catalog && catalog.limits ? catalog.limits : {}) };
  const presets = Array.isArray(catalog?.presets) ? catalog.presets : [];
  const llmProfiles = catalogLlmProfiles(catalog);
  const personas = catalogPersonas(catalog);
  const party = [];
  const defaultIds = ["fighter", "wizard-evoker"];
  for (const arch of defaultIds) {
    const found = presets.find((p) => p.id === arch);
    if (found && found.default_spec) {
      party.push({
        id: `pc-${arch}`,
        archetype: arch,
        spec: clone(found.default_spec),
        agent: "inherit",
        persona: "",
        persona_note: "",
        validation: null,
      });
    }
  }
  return {
    mode: "encounter",
    name: "Custom Encounter",
    activeRoom: 0,
    party,
    rooms: [makeRoom(0)],
    play_as: "party",
    party_agent: "heuristic-tactical",
    enemy_agent: "heuristic-tactical",
    seed: 42,
    allow_short_rest: true,
    human_reactions: "manual",
    max_rounds: DEFAULT_MAX_ROUNDS,
    llm_profiles: llmProfiles,
    personas,
    limits,
    nextPcSeq: party.length + 1,
  };
}

/**
 * Switch between `"encounter"` (1 room) and `"dungeon"` (3 rooms).
 */
export function setBuilderMode(bstate, mode) {
  const next = clone(bstate);
  if (mode !== "encounter" && mode !== "dungeon") return next;
  next.mode = mode;
  if (mode === "encounter") {
    next.rooms = [next.rooms[0] || makeRoom(0)];
    next.activeRoom = 0;
    if (next.name === "Custom Dungeon") next.name = "Custom Encounter";
  } else {
    while (next.rooms.length < 3) next.rooms.push(makeRoom(next.rooms.length));
    next.rooms = next.rooms.slice(0, 3);
    if (next.activeRoom >= 3) next.activeRoom = 0;
    if (next.name === "Custom Encounter") next.name = "Custom Dungeon";
  }
  return next;
}

/**
 * Add a PC from a catalog preset at the requested level (enforcing max_party_size).
 */
export function addPartyMember(bstate, preset, level = 5) {
  if (!preset) return { ok: false, error: "Unknown preset.", state: bstate };
  const maxParty = bstate.limits?.max_party_size || DEFAULT_LIMITS.max_party_size;
  if (bstate.party.length >= maxParty) {
    return { ok: false, error: `Party is capped at ${maxParty} PCs.`, state: bstate };
  }
  const lvl = Math.max(DEFAULT_LIMITS.min_pc_level, Math.min(DEFAULT_LIMITS.max_pc_level, Number(level) || 5));
  const spec = clone((preset.specs_by_level && preset.specs_by_level[String(lvl)]) || preset.default_spec);
  const next = clone(bstate);
  const seq = next.nextPcSeq++;
  const id = `pc-${preset.id}-${seq}`;
  if (next.party.some((p) => p.spec && p.spec.name === spec.name)) {
    spec.name = `${spec.name} ${seq}`;
  }
  next.party.push({
    id,
    archetype: preset.id,
    spec,
    agent: "inherit",
    persona: "",
    persona_note: "",
    validation: null,
  });
  return { ok: true, error: null, state: next };
}

/** Set one PC's seat driver override (`"inherit"` or an allowed driver/LLM profile ID, #180). */
export function setPcAgent(bstate, index, rawAgent) {
  if (!Array.isArray(bstate.party) || index < 0 || index >= bstate.party.length) {
    return { ok: false, error: "Invalid PC index.", state: bstate };
  }
  const agent = typeof rawAgent === "string" ? rawAgent.trim() : "";
  const allowed = allowedDriverIds(bstate);
  if (agent && agent !== "inherit" && !allowed.includes(agent)) {
    return { ok: false, error: `Unsupported seat driver '${agent}'.`, state: bstate };
  }
  const next = clone(bstate);
  next.party[index].agent = agent || "inherit";
  return { ok: true, error: null, state: next };
}

/** Set one PC's persona preset and optional short custom voice note (<= 160 chars, #180). */
export function setPcPersona(bstate, index, rawPersona, rawNote = undefined) {
  if (!Array.isArray(bstate.party) || index < 0 || index >= bstate.party.length) {
    return { ok: false, error: "Invalid PC index.", state: bstate };
  }
  const personas = catalogPersonas(bstate);
  const pid = typeof rawPersona === "string" ? rawPersona.trim() : "";
  if (pid && !personas.some((p) => p.id === pid)) {
    return { ok: false, error: `Unsupported persona '${pid}'.`, state: bstate };
  }
  const next = clone(bstate);
  next.party[index].persona = pid;
  if (rawNote !== undefined) {
    const cleaned = sanitizePersonaNote(rawNote);
    if (cleaned.length > MAX_PERSONA_NOTE_CHARS) {
      return {
        ok: false,
        error: `Custom voice note must be at most ${MAX_PERSONA_NOTE_CHARS} characters.`,
        state: bstate,
      };
    }
    next.party[index].persona_note = cleaned;
  }
  return { ok: true, error: null, state: next };
}

/**
 * Remove a PC by index (keeping at least 1 PC if enforceMin is true).
 */
export function removePartyMember(bstate, index) {
  const minParty = bstate.limits?.min_party_size || DEFAULT_LIMITS.min_party_size;
  if (bstate.party.length <= minParty) {
    return { ok: false, error: `At least ${minParty} PC is required.`, state: bstate };
  }
  if (index < 0 || index >= bstate.party.length) {
    return { ok: false, error: "Invalid PC index.", state: bstate };
  }
  const next = clone(bstate);
  const removed = next.party.splice(index, 1)[0];
  if (next.play_as === removed.id) next.play_as = "party";
  return { ok: true, error: null, state: next };
}

/**
 * Count total enemies in one room.
 */
export function roomEnemyCount(room) {
  if (!room || !Array.isArray(room.enemies)) return 0;
  return room.enemies.reduce((acc, e) => acc + Math.max(0, Number(e.count) || 0), 0);
}

/**
 * Total combatants (PCs + room enemies) for one room.
 */
export function roomCombatantCount(bstate, roomIndex = bstate.activeRoom) {
  const room = bstate.rooms[roomIndex] || bstate.rooms[0];
  return (bstate.party ? bstate.party.length : 0) + roomEnemyCount(room);
}

/**
 * Add `delta` (+1 or -1) of a monster to the active room, enforcing `#21` caps.
 */
export function adjustRoomMonster(bstate, monster, delta, roomIndex = bstate.activeRoom) {
  if (!monster || !monster.slug) return { ok: false, error: "Invalid monster.", state: bstate };
  const next = clone(bstate);
  const room = next.rooms[roomIndex];
  if (!room) return { ok: false, error: "Invalid room.", state: bstate };
  const maxEnemies = next.limits?.max_enemies_per_room || DEFAULT_LIMITS.max_enemies_per_room;
  const maxCombatants = next.limits?.max_combatants_per_encounter || DEFAULT_LIMITS.max_combatants_per_encounter;

  const existing = room.enemies.find((e) => e.monster === monster.slug);
  if (delta > 0) {
    const curEnemies = roomEnemyCount(room);
    if (curEnemies + delta > maxEnemies) {
      return { ok: false, error: `At most ${maxEnemies} enemies per room.`, state: bstate };
    }
    if (next.party.length + curEnemies + delta > maxCombatants) {
      return { ok: false, error: `Room cannot exceed ${maxCombatants} total combatants.`, state: bstate };
    }
    if (existing) {
      existing.count += delta;
    } else {
      room.enemies.push({
        monster: monster.slug,
        name: monster.name || monster.slug,
        cr: monster.cr ?? 0,
        xp: Number(monster.xp) || 0,
        coverage: monster.coverage || "partial",
        count: delta,
      });
    }
  } else if (delta < 0 && existing) {
    existing.count += delta;
    if (existing.count <= 0) {
      room.enemies = room.enemies.filter((e) => e.monster !== monster.slug);
    }
  }
  return { ok: true, error: null, state: next };
}

/**
 * Build the query string for `GET /api/builder/monsters`.
 */
export function monsterQueryString(filters = {}) {
  const params = new URLSearchParams();
  if (filters.q && String(filters.q).trim()) params.set("q", String(filters.q).trim());
  if (filters.cr_min !== undefined && filters.cr_min !== null && String(filters.cr_min).trim() !== "") {
    params.set("cr_min", String(filters.cr_min).trim());
  }
  if (filters.cr_max !== undefined && filters.cr_max !== null && String(filters.cr_max).trim() !== "") {
    params.set("cr_max", String(filters.cr_max).trim());
  }
  if (filters.type && String(filters.type).trim()) params.set("type", String(filters.type).trim());
  if (filters.coverage && String(filters.coverage).trim() && filters.coverage !== "all") {
    params.set("coverage", String(filters.coverage).trim());
  }
  const limit = Math.max(1, Math.min(100, Number(filters.limit) || 25));
  const offset = Math.max(0, Number(filters.offset) || 0);
  params.set("limit", String(limit));
  params.set("offset", String(offset));
  return params.toString();
}

/**
 * Local 5e 2024 (SRD 5.2) XP budget preview matching `builder.py:compute_encounter_budget`.
 */
export function computeLocalBudget(partyLevels, roomEnemies, xpTable = XP_TABLE_2024) {
  const levels = Array.isArray(partyLevels) ? partyLevels : [];
  let low = 0;
  let moderate = 0;
  let high = 0;
  for (const rawLvl of levels) {
    const lvl = Math.max(1, Math.min(10, Number(rawLvl) || 1));
    const row = xpTable[lvl] || xpTable[String(lvl)] || XP_TABLE_2024[1];
    low += Number(row.low) || 0;
    moderate += Number(row.moderate) || 0;
    high += Number(row.high) || 0;
  }
  let encounterXp = 0;
  let enemyCount = 0;
  for (const e of roomEnemies || []) {
    const cnt = Math.max(0, Number(e.count) || 0);
    enemyCount += cnt;
    encounterXp += cnt * (Number(e.xp) || 0);
  }
  let difficulty = "trivial";
  if (encounterXp < low) difficulty = "trivial";
  else if (encounterXp < moderate) difficulty = "low";
  else if (encounterXp < high) difficulty = "moderate";
  else if (encounterXp <= high) difficulty = "high";
  else difficulty = "deadly";

  return {
    party_xp_thresholds: { low, moderate, high },
    encounter_xp: encounterXp,
    difficulty,
    combatant_count: levels.length + enemyCount,
  };
}

/**
 * Validate builder state locally and construct the exact `POST /api/builder/launch` payload.
 */
export function buildLaunchPayload(bstate) {
  const errors = [];
  const limits = bstate.limits || DEFAULT_LIMITS;
  if (!Array.isArray(bstate.party) || bstate.party.length < limits.min_party_size || bstate.party.length > limits.max_party_size) {
    errors.push(`Party must have ${limits.min_party_size}–${limits.max_party_size} PCs.`);
  }
  const allowedDrivers = allowedDriverIds(bstate);
  const validPersonas = new Set(catalogPersonas(bstate).map((p) => p.id));
  if (!allowedDrivers.includes(bstate.party_agent)) {
    errors.push(`Unsupported party driver '${bstate.party_agent}'.`);
  }
  if (!allowedDrivers.includes(bstate.enemy_agent)) {
    errors.push(`Unsupported enemy driver '${bstate.enemy_agent}'.`);
  }
  if (Array.isArray(bstate.party)) {
    bstate.party.forEach((pc, idx) => {
      const ag = typeof pc.agent === "string" ? pc.agent.trim() : "";
      if (ag && ag !== "inherit" && !allowedDrivers.includes(ag)) {
        errors.push(`PC ${idx + 1}: unsupported seat driver '${ag}'.`);
      }
      const per = typeof pc.persona === "string" ? pc.persona.trim() : "";
      if (per && !validPersonas.has(per)) {
        errors.push(`PC ${idx + 1}: unsupported persona '${per}'.`);
      }
      const note = sanitizePersonaNote(pc.persona_note);
      if (note.length > MAX_PERSONA_NOTE_CHARS) {
        errors.push(`PC ${idx + 1}: custom voice note must be at most ${MAX_PERSONA_NOTE_CHARS} characters.`);
      }
    });
  }
  const defaultMaxRounds = bstate.max_rounds === undefined || bstate.max_rounds === null ? DEFAULT_MAX_ROUNDS : bstate.max_rounds;
  if (!isValidMaxRounds(defaultMaxRounds)) {
    errors.push(`Default max rounds must be an integer between ${MIN_MAX_ROUNDS} and ${MAX_MAX_ROUNDS}.`);
  }
  const expectedRooms = bstate.mode === "dungeon" ? 3 : 1;
  if (!Array.isArray(bstate.rooms) || bstate.rooms.length !== expectedRooms) {
    errors.push(`Mode '${bstate.mode}' requires ${expectedRooms} room(s).`);
  } else {
    bstate.rooms.forEach((room, idx) => {
      const eCnt = roomEnemyCount(room);
      if (eCnt < limits.min_enemies_per_room || eCnt > limits.max_enemies_per_room) {
        errors.push(`Room ${idx + 1} needs ${limits.min_enemies_per_room}–${limits.max_enemies_per_room} enemies.`);
      }
      if (bstate.party.length + eCnt > limits.max_combatants_per_encounter) {
        errors.push(`Room ${idx + 1} exceeds ${limits.max_combatants_per_encounter} total combatants.`);
      }
      if (room.max_rounds !== null && room.max_rounds !== undefined && !isValidMaxRounds(room.max_rounds)) {
        errors.push(`Room ${idx + 1} max rounds must be an integer between ${MIN_MAX_ROUNDS} and ${MAX_MAX_ROUNDS}.`);
      }
    });
  }
  if (!Number.isInteger(Number(bstate.seed))) {
    errors.push("Seed must be an integer.");
  }
  const humanReactions = bstate.human_reactions === undefined ? "manual" : bstate.human_reactions;
  if (!REACTION_POLICIES.includes(humanReactions)) {
    errors.push(`Unsupported reaction policy '${humanReactions}'.`);
  }
  if (errors.length) return { ok: false, errors, payload: null };

  const payload = {
    mode: bstate.mode,
    name: String(bstate.name || "Custom Encounter").trim() || "Custom Encounter",
    party: bstate.party.map((p) => {
      const row = { id: p.id, spec: clone(p.spec) };
      const ag = typeof p.agent === "string" ? p.agent.trim() : "";
      if (ag && ag !== "inherit") row.agent = ag;
      const per = typeof p.persona === "string" ? p.persona.trim() : "";
      if (per) row.persona = per;
      const note = sanitizePersonaNote(p.persona_note);
      if (note) row.persona_note = note;
      return row;
    }),
    rooms: bstate.rooms.map((r) => {
      const entry = {
        id: r.id,
        name: r.name,
        map_preset: r.map_preset,
        width_ft: Number(r.width_ft) || 50,
        height_ft: Number(r.height_ft) || 35,
        enemies: r.enemies.map((e) => ({ monster: e.monster, count: Number(e.count) || 1 })),
      };
      if (r.max_rounds !== null && r.max_rounds !== undefined) {
        entry.max_rounds = r.max_rounds;
      }
      if (r.bounds) entry.bounds = clone(r.bounds);
      if (r.terrain) entry.terrain = clone(r.terrain);
      return entry;
    }),
    play_as: bstate.play_as || "party",
    party_agent: bstate.party_agent,
    enemy_agent: bstate.enemy_agent,
    seed: Number(bstate.seed),
    allow_short_rest: Boolean(bstate.allow_short_rest),
    human_reactions: humanReactions,
    max_rounds: defaultMaxRounds,
  };
  return { ok: true, errors: [], payload };
}

/**
 * Safe default download filename for an exported ScenarioSpec or DungeonSpec JSON (#133).
 */
export function exportFilename(name, mode) {
  const fallback = mode === "dungeon" ? "custom-dungeon" : "custom-encounter";
  const slug = String(name || "")
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9-]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 48);
  const suffix = mode === "dungeon" ? "dungeon.json" : "scenario.json";
  return `${slug || fallback}.${suffix}`;
}

/**
 * Parse and pre-check uploaded JSON text before sending it to `POST /api/builder/import` (#133).
 * @param {string} rawText
 * @returns {{ ok: true, error: null, data: object } | { ok: false, error: string, data: null }}
 */
export function validateImportedJsonText(rawText) {
  if (typeof rawText !== "string" || !rawText.trim()) {
    return { ok: false, error: "Selected file is empty.", data: null };
  }
  const byteLen = new TextEncoder().encode(rawText).length;
  if (byteLen > MAX_IMPORT_BYTES) {
    return { ok: false, error: `File exceeds the ${MAX_IMPORT_BYTES}-byte builder import cap.`, data: null };
  }
  let parsed;
  try {
    parsed = JSON.parse(rawText);
  } catch {
    return { ok: false, error: "Selected file is not valid JSON.", data: null };
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    return { ok: false, error: "Imported JSON must be an object (ScenarioSpec, DungeonSpec, or Builder payload).", data: null };
  }
  return { ok: true, error: null, data: parsed };
}

/**
 * Hydrate a live Builder state from a server-normalized draft returned by
 * `POST /api/builder/import`, `POST /api/builder/edit`, or `GET /api/builder/state` (#133).
 * @param {object | null} draft
 * @param {object | null} catalog
 * @returns {{ ok: true, error: null, state: object } | { ok: false, error: string, state: null }}
 */
export function builderStateFromDraft(draft, catalog = null) {
  if (!draft || typeof draft !== "object" || Array.isArray(draft)) {
    return { ok: false, error: "Builder draft is malformed.", state: null };
  }
  const mode = draft.mode === "dungeon" ? "dungeon" : draft.mode === "encounter" ? "encounter" : null;
  if (!mode) return { ok: false, error: "Builder draft mode must be 'encounter' or 'dungeon'.", state: null };
  if (!Array.isArray(draft.party) || !draft.party.length) {
    return { ok: false, error: "Builder draft must include at least one PC.", state: null };
  }
  const expectedRooms = mode === "dungeon" ? 3 : 1;
  if (!Array.isArray(draft.rooms) || draft.rooms.length !== expectedRooms) {
    return { ok: false, error: `Mode '${mode}' requires ${expectedRooms} room(s).`, state: null };
  }
  const limits = { ...DEFAULT_LIMITS, ...(catalog && catalog.limits ? catalog.limits : {}) };
  const llmProfiles = catalogLlmProfiles(catalog);
  const personas = catalogPersonas(catalog);
  const allowedDrivers = allowedDriverIds(catalog);
  const validPersonas = new Set(personas.map((p) => p.id));
  const party = draft.party.map((p, idx) => {
    const rawAgent = typeof p.agent === "string" ? p.agent.trim() : "";
    const agent = rawAgent && rawAgent !== "inherit" && allowedDrivers.includes(rawAgent) ? rawAgent : "inherit";
    const rawPersona = typeof p.persona === "string" ? p.persona.trim() : "";
    const persona = rawPersona && validPersonas.has(rawPersona) ? rawPersona : "";
    const personaNote = sanitizePersonaNote(p.persona_note).slice(0, MAX_PERSONA_NOTE_CHARS);
    return {
      id: String(p.id || `pc-${idx + 1}`),
      archetype: String(p.archetype || p.spec?.class || "custom"),
      spec: clone(p.spec),
      agent,
      persona,
      persona_note: personaNote,
      validation: p.validation ? clone(p.validation) : null,
    };
  });
  const partyIds = new Set(party.map((p) => p.id));
  const defaultMaxRounds = isValidMaxRounds(draft.max_rounds) ? draft.max_rounds : DEFAULT_MAX_ROUNDS;
  const rooms = draft.rooms.map((r, idx) => {
    const rawCap = r.max_rounds;
    const roomCap = isValidMaxRounds(rawCap) && rawCap !== defaultMaxRounds ? rawCap : null;
    return {
      id: String(r.id || `room-${idx + 1}`),
      name: String(r.name || `Room ${idx + 1}`),
      map_preset: String(r.map_preset || "open-hall"),
      width_ft: Number(r.width_ft) || 50,
      height_ft: Number(r.height_ft) || 35,
      bounds: r.bounds ? clone(r.bounds) : null,
      terrain: r.terrain ? clone(r.terrain) : null,
      max_rounds: roomCap,
      enemies: Array.isArray(r.enemies)
        ? r.enemies.map((e) => ({
            monster: String(e.monster),
            name: String(e.name || e.monster),
            cr: e.cr ?? 0,
            xp: Number(e.xp) || 0,
            coverage: String(e.coverage || "partial"),
            count: Math.max(1, Number(e.count) || 1),
          }))
        : [],
    };
  });
  const playAs =
    draft.play_as === "party" || draft.play_as === "dm" || partyIds.has(draft.play_as)
      ? draft.play_as
      : "party";
  const partyAgent = allowedDrivers.includes(draft.party_agent) ? draft.party_agent : "heuristic-tactical";
  const enemyAgent = allowedDrivers.includes(draft.enemy_agent) ? draft.enemy_agent : "heuristic-tactical";
  const seed = Number.isInteger(Number(draft.seed)) ? Number(draft.seed) : 42;
  const humanReactions = REACTION_POLICIES.includes(draft.human_reactions) ? draft.human_reactions : "manual";
  return {
    ok: true,
    error: null,
    state: {
      mode,
      name: String(draft.name || (mode === "dungeon" ? "Custom Dungeon" : "Custom Encounter")),
      activeRoom: 0,
      party,
      rooms,
      play_as: playAs,
      party_agent: partyAgent,
      enemy_agent: enemyAgent,
      seed,
      allow_short_rest: draft.allow_short_rest !== undefined ? Boolean(draft.allow_short_rest) : true,
      human_reactions: humanReactions,
      max_rounds: defaultMaxRounds,
      llm_profiles: llmProfiles,
      personas,
      limits,
      nextPcSeq: party.length + 1,
    },
  };
}

/**
 * Validate a Short Rest plan for `POST /api/short-rest`.
 */
export function validateShortRestPlan(partySummary, plan) {
  const errors = [];
  if (!plan || typeof plan !== "object") return { ok: true, errors: [], plan: null };
  const clean = {};
  for (const [pcId, choice] of Object.entries(plan)) {
    const pc = partySummary && partySummary[pcId];
    if (!pc) continue;
    const hdRem = Number(pc.hit_dice?.remaining ?? 0);
    const spend = Number(choice.hit_dice_to_spend ?? 0);
    if (!Number.isInteger(spend) || spend < 0 || spend > hdRem) {
      errors.push(`${pc.name || pcId}: Hit Dice to spend must be 0–${hdRem}.`);
    }
    const entry = { hit_dice_to_spend: Math.max(0, Math.min(hdRem, Math.trunc(spend) || 0)) };
    if (choice.arcane_recovery_slots && typeof choice.arcane_recovery_slots === "object") {
      const budget = Math.ceil((Number(pc.level) || 1) / 2);
      let used = 0;
      const recSlots = {};
      for (const [lvlStr, cntRaw] of Object.entries(choice.arcane_recovery_slots)) {
        const lvl = Number(lvlStr);
        const cnt = Number(cntRaw) || 0;
        if (cnt <= 0) continue;
        if (!Number.isInteger(lvl) || lvl < 1 || lvl > 5) {
          errors.push(`${pc.name || pcId}: Arcane Recovery only restores L1–L5 slots.`);
        }
        used += lvl * cnt;
        recSlots[String(lvl)] = cnt;
      }
      if (used > budget) {
        errors.push(`${pc.name || pcId}: Arcane Recovery total levels (${used}) exceeds budget (${budget}).`);
      }
      if (Object.keys(recSlots).length) entry.arcane_recovery_slots = recSlots;
    }
    clean[pcId] = entry;
  }
  return { ok: errors.length === 0, errors, plan: clean };
}

// ---- Short Rest intermission rows (#335) ------------------------------------

/**
 * Expected HP from one Hit Die, matching the engine: each die heals max(1, roll + CON mod).
 * @returns {number} exact expectation, unrounded
 */
export function hitDieExpectation(die, conMod) {
  const d = Math.max(1, Number(die) || 1);
  const con = Number(conMod) || 0;
  let total = 0;
  for (let r = 1; r <= d; r += 1) total += Math.max(1, r + con);
  return total / d;
}

/** HP after spending `n` Hit Dice at their expected value, capped at max HP (rounded down). */
export function restHpPreview(pc, n) {
  const hd = pc.hit_dice || {};
  const spend = Math.max(0, Math.min(Number(hd.remaining) || 0, Number(n) || 0));
  const gain = spend * hitDieExpectation(hd.die, pc.con_mod);
  return Math.min(Number(pc.hp_max) || 0, Math.floor((Number(pc.hp) || 0) + gain));
}

const REST_RESOURCE_NAMES = {
  second_wind: "Second Wind",
  action_surge: "Action Surge",
  lay_on_hands: "Lay on Hands",
  channel_divinity: "Channel Divinity",
  arcane_recovery: "Arcane Recovery",
};
const RECHARGE_TEXT = {
  short_rest_one: "Short Rest restores 1",
  short_rest_all: "Short Rest restores all",
  long_rest: "Long Rest only",
};

/**
 * Read-only facts for one party row on the Short Rest screen, from the carryover `party_summary` entry.
 * @returns {{ label: string|null, hpRatio: number, conditions: string[], exhaustion: number,
 *   slots: string, resources: { name: string, text: string, restores: boolean }[], freeCasts: string[],
 *   perDie: string }}
 */
export function restRowModel(pc, classLabel = null) {
  const hpMax = Math.max(1, Number(pc.hp_max) || 1);
  const conditions = (Array.isArray(pc.conditions) ? pc.conditions : [])
    .map((c) => (typeof c === "string" ? c : c && typeof c === "object" ? String(c.condition || "") : ""))
    .map((c) => c.split(":").pop())
    .filter(Boolean);
  const slotsMax = pc.slots_max && typeof pc.slots_max === "object" ? pc.slots_max : {};
  const slotsNow = pc.slots && typeof pc.slots === "object" ? pc.slots : {};
  const slots = Object.keys(slotsMax)
    .sort((a, b) => Number(a) - Number(b))
    .map((k) => `L${k} ${Number(slotsNow[k] ?? 0)}/${Number(slotsMax[k])}`)
    .join(" · ");
  const resources = Object.entries(pc.class_resources || {})
    .filter(([, r]) => r && typeof r === "object")
    .map(([k, r]) => {
      const used = Math.max(0, Number(r.max) - Number(r.remaining));
      const unit = k === "lay_on_hands" ? " HP" : "";
      const recharge = RECHARGE_TEXT[r.recharge] || (r.recharge ? String(r.recharge).replaceAll("_", " ") : "");
      return {
        name: REST_RESOURCE_NAMES[k] || k.replaceAll("_", " "),
        text: `${Number(r.remaining)}/${Number(r.max)}${unit} left (${used}${unit} used)${recharge ? ` · ${recharge}` : ""}`,
        restores: String(r.recharge || "").startsWith("short_rest") && used > 0,
      };
    });
  const freeCasts = [];
  for (const [list, casts] of Object.entries(pc.feat_free_casts || {})) {
    for (const [spell, left] of Object.entries(casts || {})) {
      freeCasts.push(`Magic Initiate (${list}): ${spell.replaceAll("-", " ")} ${Number(left) > 0 ? "unused" : "used"} · Long Rest`);
    }
  }
  const hd = pc.hit_dice || { die: 8 };
  const exp = hitDieExpectation(hd.die, pc.con_mod);
  const con = Number(pc.con_mod) || 0;
  return {
    label: classLabel,
    hpRatio: Math.max(0, Math.min(1, (Number(pc.hp) || 0) / hpMax)),
    conditions,
    exhaustion: Number(pc.exhaustion_level) || 0,
    slots,
    resources,
    freeCasts,
    perDie: `≈${exp.toFixed(1)} HP per die (d${hd.die} ${con >= 0 ? "+" : ""}${con} CON, min 1)`,
  };
}

// ---- PC Customize Drawer Helpers (#128) ------------------------------------

/**
 * Compute 5e 2024 point-buy spend (8..15, budget 27) for a 6-ability map.
 */
export function pointBuySpent(abilities) {
  let spent = 0;
  let validRange = true;
  for (const ab of ABILITY_KEYS) {
    const v = Number(abilities && abilities[ab]);
    if (!Number.isInteger(v) || !(v in POINT_BUY_COSTS)) {
      validRange = false;
    } else {
      spent += POINT_BUY_COSTS[v];
    }
  }
  return { ok: validRange && spent <= POINT_BUY_BUDGET, spent, remaining: POINT_BUY_BUDGET - spent };
}

/**
 * Unambiguous point-buy budget label showing spent and remaining points (#157).
 */
export function pointBuyBudgetLabel(pbInfo) {
  const spent = Number(pbInfo?.spent ?? 0);
  const remaining = Number(pbInfo?.remaining ?? POINT_BUY_BUDGET - spent);
  if (remaining < 0) {
    return `${spent}/${POINT_BUY_BUDGET} spent (over by ${-remaining})`;
  }
  return `${spent}/${POINT_BUY_BUDGET} spent · ${remaining} left`;
}

/**
 * Pure display model for one ability cell in the PC Customize drawer (#157):
 * distinguishes base vs final score (including background ASI and level ASI increases)
 * and computes exact point-buy `-`/`+` enabled states.
 */
export function abilityScoreDisplay(spec, abilityKey, pbInfo = null) {
  const ab = String(abilityKey || "").toLowerCase();
  const base = Number(spec?.base_abilities?.[ab] ?? 10);
  const bgBonus = Number(spec?.background_asi?.[ab] || 0);
  const level = Math.max(1, Number(spec?.level) || 1);
  let asiBonus = 0;
  for (const choice of Array.isArray(spec?.asi_choices) ? spec.asi_choices : []) {
    if (!choice || choice.type !== "asi") continue;
    if (Number(choice.level) > level) continue;
    const inc = Number(choice.increases && choice.increases[ab]);
    if (Number.isFinite(inc) && inc > 0) asiBonus += inc;
  }
  const totalBonus = bgBonus + asiBonus;
  const finalScore = Math.min(20, base + totalBonus);
  const pb = pbInfo || pointBuySpent(spec?.base_abilities);
  const nextCost =
    base >= 8 && base < 15 && base in POINT_BUY_COSTS && base + 1 in POINT_BUY_COSTS
      ? POINT_BUY_COSTS[base + 1] - POINT_BUY_COSTS[base]
      : Infinity;
  const canDecrease = base > 8;
  const canIncrease = base < 15 && pb.remaining >= nextCost;
  const label = ab.toUpperCase();
  const headerText = totalBonus > 0 ? `${label} (+${totalBonus})` : label;
  const summaryText = totalBonus > 0 ? `Base ${base} → ${finalScore}` : `Base ${base}`;
  return {
    ability: ab,
    label,
    base,
    bgBonus,
    asiBonus,
    totalBonus,
    finalScore,
    headerText,
    summaryText,
    canDecrease,
    canIncrease,
  };
}

/** True when `classInfo` is proficient with the given armor category ("light"|"medium"|"heavy"). */
export function isClassProficientWithArmor(classInfo, armorCategory) {
  const profs = Array.isArray(classInfo?.proficiencies) ? classInfo.proficiencies : [];
  if (!armorCategory) return true;
  return profs.includes("all-armor") || profs.includes(`${String(armorCategory).toLowerCase()}-armor`);
}

/** True when `classInfo` is proficient with shields. */
export function isClassProficientWithShield(classInfo) {
  const profs = Array.isArray(classInfo?.proficiencies) ? classInfo.proficiencies : [];
  return profs.includes("shields");
}

/** True when `classInfo` is proficient with a catalog weapon row. */
export function isClassProficientWithWeapon(classInfo, weapon) {
  const profs = Array.isArray(classInfo?.proficiencies) ? classInfo.proficiencies : [];
  if (!weapon) return false;
  const wcat = String(weapon.weapon_category || "").toLowerCase();
  if (wcat === "simple" && profs.includes("simple-weapons")) return true;
  if (wcat === "martial" && profs.includes("martial-weapons")) return true;
  const slug = String(weapon.slug || "").toLowerCase();
  return profs.includes(slug) || profs.includes(`${slug}s`);
}

/**
 * Derive class-scoped customization options for one PC spec from `/api/builder/catalog`.
 */
export function pcClassOptions(spec, catalog) {
  const opts = catalog?.character_options || {};
  const cls = String(spec?.class || "");
  const level = Math.max(1, Math.min(10, Number(spec?.level) || 1));
  const classInfo = (opts.classes || []).find((c) => c.slug === cls) || null;
  const subclasses = (opts.subclasses || []).filter((s) => s.class === cls);
  const fightingStyles = opts.fighting_styles || [];
  const fsLevel = classInfo?.fighting_style_level;
  const canPickFightingStyle = Number.isInteger(fsLevel) && level >= fsLevel && fightingStyles.length > 0;
  const maxMasteries = Number(classInfo?.weapon_mastery_by_level?.[String(level)] ?? 0);
  const scRow = classInfo?.spellcasting_by_level?.[String(level)] || null;
  const spellLimits = scRow
    ? {
        cantrips: Number(scRow.cantrips) || 0,
        prepared: Number(scRow.prepared) || 0,
        max_slot_level: Number(scRow.max_slot_level) || 0,
      }
    : { cantrips: 0, prepared: 0, max_slot_level: 0 };
  const allSpells = Array.isArray(opts.spells) ? opts.spells : [];
  const classCantrips = spellLimits.cantrips > 0 ? allSpells.filter((s) => s.level === 0 && Array.isArray(s.classes) && s.classes.includes(cls)) : [];
  const classLeveledSpells =
    spellLimits.prepared > 0 && spellLimits.max_slot_level > 0
      ? allSpells.filter((s) => s.level >= 1 && s.level <= spellLimits.max_slot_level && Array.isArray(s.classes) && s.classes.includes(cls))
      : [];
  return {
    classInfo,
    subclasses,
    fightingStyles,
    canPickFightingStyle,
    maxMasteries,
    spellLimits,
    classCantrips,
    classLeveledSpells,
  };
}

/**
 * Update PC species, subspecies, and legal size while keeping `extra_origin_feat` legal (Human Versatile).
 * Always produces a size allowed by `species.size_options` (preserving the current size when legal, e.g. Tiefling).
 */
export function applyPcSpecies(spec, speciesSlug, subspeciesSlug, catalog, sizeOverride = null) {
  const next = clone(spec);
  const spList = catalog?.character_options?.species || [];
  const sp = spList.find((s) => s.slug === speciesSlug) || null;
  next.species = speciesSlug;
  const subs = Array.isArray(sp?.subspecies) ? sp.subspecies : [];
  if (!subs.length) {
    next.subspecies = null;
  } else if (subspeciesSlug && subs.includes(subspeciesSlug)) {
    next.subspecies = subspeciesSlug;
  } else {
    next.subspecies = subs[0];
  }
  const sizeOptions =
    Array.isArray(sp?.size_options) && sp.size_options.length
      ? sp.size_options.map(String)
      : sp?.size
        ? [String(sp.size)]
        : [];
  if (sizeOptions.length) {
    const matchSize = (cand) =>
      cand ? sizeOptions.find((s) => s.toLowerCase() === String(cand).trim().toLowerCase()) || null : null;
    next.size = matchSize(sizeOverride) || matchSize(next.size) || sizeOptions[0];
  }
  if (sp && sp.extra_origin_feat) {
    const originFeats = (catalog?.character_options?.origin_feats || []).map((f) => f.slug);
    if (!next.extra_origin_feat || next.extra_origin_feat === next.origin_feat) {
      const alt = originFeats.find((f) => f !== next.origin_feat) || "alert";
      next.extra_origin_feat = alt;
    }
  } else {
    delete next.extra_origin_feat;
    if (next.origin_feat !== "magic-initiate") delete next.feat_spells;
  }
  return next;
}

/** Update PC background, syncing its granted Origin feat and valid 2024 background ASI. */
export function applyPcBackground(spec, backgroundSlug, catalog) {
  const next = clone(spec);
  const bgList = catalog?.character_options?.backgrounds || [];
  const bg = bgList.find((b) => b.slug === backgroundSlug) || null;
  next.background = backgroundSlug;
  if (bg) {
    if (bg.feat) next.origin_feat = bg.feat;
    const allowed = Array.isArray(bg.ability_scores) ? bg.ability_scores : [];
    const curKeys = Object.keys(next.background_asi || {});
    const curValid = curKeys.length >= 2 && curKeys.every((k) => allowed.includes(k));
    if (!curValid && allowed.length >= 2) {
      next.background_asi = { [allowed[0]]: 2, [allowed[1]]: 1 };
    }
    if (next.extra_origin_feat && next.extra_origin_feat === next.origin_feat) {
      const originFeats = (catalog?.character_options?.origin_feats || []).map((f) => f.slug);
      next.extra_origin_feat = originFeats.find((f) => f !== next.origin_feat) || "skilled";
    }
    if (next.feat_spells) delete next.feat_spells;
  }
  return next;
}

/** Apply a valid 2024 background ASI distribution (`"2-1"` or `"1-1-1"`). */
export function applyPcBackgroundAsi(spec, mode, primaryAb, secondaryAb, allowedAbilities) {
  const next = clone(spec);
  const allowed = Array.isArray(allowedAbilities) ? allowedAbilities : [];
  if (mode === "1-1-1" && allowed.length >= 3) {
    next.background_asi = { [allowed[0]]: 1, [allowed[1]]: 1, [allowed[2]]: 1 };
    return next;
  }
  const p = allowed.includes(primaryAb) ? primaryAb : allowed[0];
  const s = allowed.includes(secondaryAb) && secondaryAb !== p ? secondaryAb : allowed.find((a) => a !== p);
  if (p && s) {
    next.background_asi = { [p]: 2, [s]: 1 };
  }
  return next;
}

/** Set or clear a PC's subclass (L3+). */
export function applyPcSubclass(spec, subclassSlug) {
  const next = clone(spec);
  next.subclass = subclassSlug || null;
  return next;
}

/** Set or clear a PC's fighting style. */
export function applyPcFightingStyle(spec, styleSlug) {
  const next = clone(spec);
  if (styleSlug) next.fighting_style = styleSlug;
  else delete next.fighting_style;
  return next;
}

/** Add a weapon slug to `spec.equipment.weapons` (deduplicated). */
export function addPcWeapon(spec, weaponSlug) {
  if (!weaponSlug) return { ok: false, error: "Choose a weapon to add.", spec };
  const next = clone(spec);
  next.equipment = next.equipment || { armor: null, shield: false, weapons: [] };
  next.equipment.weapons = Array.isArray(next.equipment.weapons) ? [...next.equipment.weapons] : [];
  if (next.equipment.weapons.includes(weaponSlug)) {
    return { ok: false, error: `Weapon '${weaponSlug}' is already in the loadout.`, spec };
  }
  next.equipment.weapons.push(weaponSlug);
  return { ok: true, error: null, spec: next };
}

/** Remove a weapon slug from `spec.equipment.weapons` and from `weapon_mastery_weapons`. */
export function removePcWeapon(spec, weaponSlug) {
  const next = clone(spec);
  next.equipment = next.equipment || { armor: null, shield: false, weapons: [] };
  const list = Array.isArray(next.equipment.weapons) ? next.equipment.weapons : [];
  next.equipment.weapons = list.filter((w) => w !== weaponSlug);
  if (Array.isArray(next.weapon_mastery_weapons)) {
    next.weapon_mastery_weapons = next.weapon_mastery_weapons.filter((w) => w !== weaponSlug);
  }
  return { ok: true, error: null, spec: next };
}

/** Toggle a weapon in `spec.weapon_mastery_weapons`, respecting `maxMasteries`. */
export function togglePcMastery(spec, weaponSlug, maxMasteries) {
  const next = clone(spec);
  const current = Array.isArray(next.weapon_mastery_weapons) ? [...next.weapon_mastery_weapons] : [];
  if (current.includes(weaponSlug)) {
    next.weapon_mastery_weapons = current.filter((w) => w !== weaponSlug);
    return { ok: true, error: null, spec: next };
  }
  if (maxMasteries <= 0) {
    return { ok: false, error: "This class has no Weapon Mastery picks at this level.", spec };
  }
  if (current.length >= maxMasteries) {
    return { ok: false, error: `At most ${maxMasteries} Weapon Mastery pick(s) allowed.`, spec };
  }
  current.push(weaponSlug);
  next.weapon_mastery_weapons = current;
  return { ok: true, error: null, spec: next };
}

/** Switch `spec.ability_method` between `"point_buy"` and `"standard_array"` cleanly. */
export function setPcAbilityMethod(spec, method) {
  const next = clone(spec);
  const cur = next.base_abilities || { str: 10, dex: 10, con: 10, int: 10, wis: 10, cha: 10 };
  if (method === "standard_array") {
    next.ability_method = "standard_array";
    const ranked = [...ABILITY_KEYS].sort((a, b) => (Number(cur[b]) || 0) - (Number(cur[a]) || 0));
    const mapped = {};
    ranked.forEach((ab, i) => {
      mapped[ab] = STANDARD_ARRAY[i];
    });
    next.base_abilities = mapped;
    return next;
  }
  next.ability_method = "point_buy";
  const clamped = {};
  for (const ab of ABILITY_KEYS) {
    clamped[ab] = Math.max(8, Math.min(15, Number(cur[ab]) || 8));
  }
  while (pointBuySpent(clamped).spent > POINT_BUY_BUDGET) {
    const highest = [...ABILITY_KEYS].sort((a, b) => clamped[b] - clamped[a])[0];
    if (clamped[highest] <= 8) break;
    clamped[highest] -= 1;
  }
  next.base_abilities = clamped;
  return next;
}

/** Assign `newScore` in standard-array mode by swapping with whichever ability holds `newScore`. */
export function assignStandardArrayScore(spec, abilityKey, newScore) {
  const next = clone(spec);
  const val = Number(newScore);
  if (!ABILITY_KEYS.includes(abilityKey) || !STANDARD_ARRAY.includes(val)) return next;
  next.ability_method = "standard_array";
  next.base_abilities = next.base_abilities || { str: 15, dex: 14, con: 13, int: 12, wis: 10, cha: 8 };
  const prev = Number(next.base_abilities[abilityKey]);
  const other = ABILITY_KEYS.find((k) => k !== abilityKey && Number(next.base_abilities[k]) === val);
  next.base_abilities[abilityKey] = val;
  if (other) next.base_abilities[other] = prev;
  return next;
}

/** Adjust one base ability by `delta` (+1 or -1) in point-buy mode (8..15, <=27 pts). */
export function adjustPointBuyScore(spec, abilityKey, delta) {
  if (!ABILITY_KEYS.includes(abilityKey)) return { ok: false, error: "Unknown ability.", spec };
  const next = clone(spec);
  next.ability_method = "point_buy";
  next.base_abilities = next.base_abilities || { str: 8, dex: 8, con: 8, int: 8, wis: 8, cha: 8 };
  const cur = Number(next.base_abilities[abilityKey]) || 8;
  const target = cur + delta;
  if (target < 8 || target > 15) {
    return { ok: false, error: "Point-buy scores must be between 8 and 15.", spec };
  }
  next.base_abilities[abilityKey] = target;
  const pb = pointBuySpent(next.base_abilities);
  if (!pb.ok) {
    return { ok: false, error: `Not enough point-buy points (${POINT_BUY_BUDGET} pt budget).`, spec };
  }
  return { ok: true, error: null, spec: next };
}

/** Toggle a cantrip or prepared spell on a PC spec, enforcing the class/level limit. */
export function togglePcSpell(spec, spellSlug, isCantrip, limit) {
  const next = clone(spec);
  const field = isCantrip ? "cantrips" : "prepared_spells";
  const list = Array.isArray(next[field]) ? [...next[field]] : [];
  if (list.includes(spellSlug)) {
    next[field] = list.filter((s) => s !== spellSlug);
    return { ok: true, error: null, spec: next };
  }
  if (limit > 0 && list.length >= limit) {
    return {
      ok: false,
      error: `At most ${limit} ${isCantrip ? "cantrip" : "prepared spell"}(s) allowed at this level.`,
      spec,
    };
  }
  list.push(spellSlug);
  next[field] = list;
  return { ok: true, error: null, spec: next };
}
