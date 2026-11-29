import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  DM_STYLES,
  NARRATION_KINDS,
  NARRATION_SOURCES,
  newNarrationEntries,
  validateNarrationEntry,
  validateState,
} from "../tabletop/tabletop-model.js";
import {
  formatNarrationMeta,
  kindLabel,
  styleLabel,
} from "../tabletop/narrator-view.js";

function baseState(over = {}) {
  return {
    status: "awaiting_input",
    scenario: { id: "goblin-ambush", name: "Goblin Ambush" },
    seat: "pc-bram",
    features: { nl: false, save: true, out_trace: false, resume: false, narrator: true },
    dm_style: "classic",
    narration: [
      { seq: 1, kind: "scene", round: 1, room_index: null, text: "Torchlight flickers along the ambush trail.", source: "offline" },
    ],
    narration_next: 1,
    narration_pending: false,
    decision: 1,
    view: {
      round: 1,
      scenario: { id: "goblin-ambush", name: "Goblin Ambush" },
      self: {
        id: "pc-bram", name: "Bram Ironhand", side: "party", kind: "pc", position: { x: 0, y: 0 }, hp: 12, hp_max: 12, temp_hp: 0, ac: 19,
        speed_ft: 30, movement_remaining_ft: 30, conditions: [], concentration: null, effects: [], heroic_inspiration: true,
        resources: { action: true, bonus_action: true, reaction: true, attacks_remaining: 0 }, slots: {}, death_saves: { successes: 0, failures: 0 },
      },
      allies: [],
      enemies: [
        { id: "goblin-1", name: "Goblin Scout A", position: { x: 20, y: 0 }, alive: true, hp_band: "unharmed", conditions: [], effects: [] },
      ],
      can_reroll: false,
      table_talk: [],
      recent_events: [],
      retry_feedback: null,
    },
    menu: [
      { index: 1, category: "turn", label: "End Turn", summary: "", intent: { type: "end_turn", actor_id: "pc-bram" }, meta: {} },
    ],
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

test("validateState accepts valid narrator fields and fails closed on malformed values", () => {
  assert.deepEqual([...DM_STYLES].sort(), ["cinematic", "classic", "terse"]);
  assert.deepEqual([...NARRATION_KINDS].sort(), ["action", "finish", "rest", "scene"]);
  assert.deepEqual([...NARRATION_SOURCES].sort(), ["llm", "offline"]);

  assert.equal(validateState(baseState()).ok, true);
  assert.equal(validateState(baseState({ dm_style: "terse", narration_pending: true })).ok, true);
  assert.equal(validateState(baseState({ dm_style: "cinematic", narration: [], narration_next: 0 })).ok, true);
  assert.equal(validateState(baseState({ features: { nl: false, save: true, out_trace: false, resume: false, narrator: false }, dm_style: null, narration: [], narration_next: 0, narration_pending: false })).ok, true);

  const badPayloads = [
    baseState({ features: { nl: false, save: true, out_trace: false, resume: false, narrator: "yes" } }),
    baseState({ dm_style: "bardic" }),
    baseState({ dm_style: 42 }),
    baseState({ narration: "not-an-array" }),
    baseState({ narration: [{ seq: 0, kind: "scene", round: 1, room_index: null, text: "bad seq", source: "offline" }] }),
    baseState({ narration: [{ seq: "1", kind: "scene", round: 1, room_index: null, text: "str seq", source: "offline" }] }),
    baseState({ narration: [{ seq: 1, kind: "whisper", round: 1, room_index: null, text: "bad kind", source: "offline" }] }),
    baseState({ narration: [{ seq: 1, kind: "scene", round: "1", room_index: null, text: "bad round", source: "offline" }] }),
    baseState({ narration: [{ seq: 1, kind: "scene", round: 1, room_index: "0", text: "bad room", source: "offline" }] }),
    baseState({ narration: [{ seq: 1, kind: "scene", round: 1, room_index: null, text: 123, source: "offline" }] }),
    baseState({ narration: [{ seq: 1, kind: "scene", round: 1, room_index: null, text: "bad src", source: "remote" }] }),
    baseState({ narration_next: -1 }),
    baseState({ narration_next: "2" }),
    baseState({ narration_pending: "no" }),
  ];
  for (const bad of badPayloads) {
    assert.equal(validateState(bad).ok, false, JSON.stringify(bad).slice(0, 120));
  }
  assert.equal(validateNarrationEntry(null), false);
});

test("newNarrationEntries deduplicates and sorts strictly after lastSeq", () => {
  const entries = [
    { seq: 4, kind: "action", round: 1, room_index: 0, text: "Fourth", source: "llm" },
    { seq: 2, kind: "action", round: 1, room_index: 0, text: "Second", source: "offline" },
    { seq: 2, kind: "action", round: 1, room_index: 0, text: "Duplicate", source: "offline" },
    { seq: 1, kind: "scene", round: 1, room_index: 0, text: "First", source: "offline" },
    { seq: 3, kind: "rest", round: null, room_index: 0, text: "Third", source: "offline" },
  ];
  assert.deepEqual(
    newNarrationEntries(entries, 1).map((e) => e.seq),
    [2, 3, 4],
  );
  assert.deepEqual(
    newNarrationEntries(entries, 0).map((e) => e.seq),
    [1, 2, 3, 4],
  );
  assert.deepEqual(newNarrationEntries(entries, 4), []);
});

test("kindLabel, styleLabel, and formatNarrationMeta format chronicle headers cleanly", () => {
  assert.equal(kindLabel("scene"), "Scene");
  assert.equal(kindLabel("action"), "Action");
  assert.equal(kindLabel("rest"), "Short Rest");
  assert.equal(kindLabel("finish"), "Epilogue");

  assert.equal(styleLabel("classic"), "Classic");
  assert.equal(styleLabel("terse"), "Terse");
  assert.equal(styleLabel("cinematic"), "Cinematic");

  assert.equal(formatNarrationMeta({ kind: "action", round: 2, room_index: 0 }), "Room 1 · Round 2");
  assert.equal(formatNarrationMeta({ kind: "scene", round: 1, room_index: null }), "Round 1");
  assert.equal(formatNarrationMeta({ kind: "rest", round: null, room_index: 1 }), "Room 2 · Short Rest");
  assert.equal(formatNarrationMeta({ kind: "rest", round: null, room_index: null }), "Short Rest");
  assert.equal(formatNarrationMeta({ kind: "finish", round: 4, room_index: null }), "Epilogue");
  assert.equal(formatNarrationMeta({ kind: "finish", round: 4, room_index: 2 }), "Room 3 · Epilogue");
});

test("narrator-view.js obeys ADR 0001 CSP, font hygiene, and stays off the Pages allowlist", () => {
  const src = readFileSync(new URL("../tabletop/narrator-view.js", import.meta.url), "utf8");
  assert.doesNotMatch(src, /innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|new Function/);
  assert.doesNotMatch(src, /\.style\b/);
  assert.doesNotMatch(src, /setAttribute\(\s*["']style["']/);
  assert.doesNotMatch(src, /localStorage|sessionStorage|document\.cookie/);
  assert.doesNotMatch(src, /https?:\/\//);
  assert.doesNotMatch(src, /\bInter\b/);
  const sites = readFileSync(new URL("../../scripts/site_files.py", import.meta.url), "utf8");
  assert.doesNotMatch(sites, /narrator-view/);
});
