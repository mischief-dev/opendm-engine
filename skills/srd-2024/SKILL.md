---
name: srd-2024
description: Query, validate and play SRD 5.2 rules locally. Use for rules lookups, cross-references (masteries, conditions, spells, feats, species, monsters), character builds, and deterministic combat. It serves progressive-disclosure search and single-shot resolved bundles over MCP (`bin/srd-mcp`), a CLI (`bin/srd`) or compiled Markdown cards (`dist/cards/`), plus a rules engine for character compilation and encounters, and a multi-agent arena for scored play.
metadata:
  version: "0.4.0"
---

# SRD 5.2 Agent Playbook

Use this skill whenever answering SRD 5.2 rules questions, building or validating characters, designing encounters, or resolving mechanical cross-references (weapon masteries, conditions, damage types, spells, feats, species, monsters).

All queries run locally and read-only against `dist/srd2024.sqlite` (25 resource types, 2,029 entities, zero external server calls).

---

## Core Workflow Rules

### 1. Progressive Disclosure First (Cheap Stubs Before Full Rules)
Do **not** fetch large cards blindly. Start with low-token discovery calls:
- **Unknown category or facets:** call `srd_list()` (or `bin/srd list`) to see all 25 resource types, entity counts, and filterable facet keys.
- **Structured filtering:** call `srd_list(type=..., filters={...})` (e.g., `spells` with `level=3`, `class=wizard`, `school=evocation`; `monsters` with `cr=1`, `creature_type=undead`; `equipment` with `mastery=sap`; `magic-items` with `rarity=legendary`, `attunement=true`).
- **Keyword / fuzzy lookup:** call `srd_search(query, types=[...], limit=10)` (returns compact 1-line stubs only—never full cards).

### 2. One-Shot Resolved Bundles (Eliminate N+1 Lookups)
Once you know the entity you need, fetch it with `srd_get(id, depth=1, max_tokens=2000)` (or `bin/srd get <id> --depth 1 --max-tokens 2000`).
- A single call returns the root card **plus** its referenced mechanical rules prioritized by tier:
  - **Tier 1 (expanded in full first):** `conditions`, `damage-types`, `weapon-mastery-properties`, `weapon-properties`, `magic-schools`, `skills`, `ability-scores`, `feats`, `poisons`, `spells`, `traits`.
  - **Tier 2 / Tier 3:** character/gameplay entities and high-fan-out containers (`classes`, `equipment-categories`, `levels`, `proficiencies`); large hubs (>400 est. tokens) automatically downgrade to 1-line summary stubs so they never crowd out core rules.
- Example: `srd_get("equipment:longsword", depth=1)` returns Longsword together with Sap mastery, Versatile property, and Slashing damage in one round trip.
- Use `depth=0` when you only want the root card itself; increase `max_tokens` (up to `16000`) or `depth=2` only when a multi-hop mechanic requires it.
- Check the trailing HTML footer (`<!-- bundle: id=... depth=... tokens~=.../... full=... summary=... omitted=... -->`) to see if any referenced rules were summarized or omitted.

### 3. Always Disambiguate With Canonical `type:slug` IDs
53 bare slugs exist in multiple resource types (for example: `shield` -> `equipment:shield` & `spells:shield`; `druid` -> `classes:druid` & `monsters:druid`; `light` -> `spells:light` & `weapon-properties:light`; `acid` -> `damage-types:acid` & `equipment:acid`).
- Prefer canonical `type:slug` IDs whenever known.
- If a bare slug or name returns `status: "ambiguous"`, inspect the returned `candidates` list and re-query with the exact canonical ID. Never guess silently.

### 4. Reverse & Directed Graph Lookups
Use `srd_graph(id, direction="in")` (or `bin/srd graph <id> --direction in`) for inverse mechanical questions:
- *"Which weapons have the Sap mastery?"* -> `srd_graph("weapon-mastery-properties:sap", direction="in")`
- *"Which monsters inflict or are immune to Paralyzed?"* -> `srd_graph("conditions:paralyzed", direction="in")`
- *"Which spells belong to Evocation?"* -> `srd_graph("magic-schools:evocation", direction="in")`
- Use `direction="out"` or `direction="both"` and optional `rel` / `depth=2` to explore relationships without loading full card bodies.

### 5. Batch Validation for Character Builds & Encounters
Before finalizing a character build, spell loadout, or encounter roster, call `srd_validate(ids=[...])` (1..50 IDs):
- Classifies every reference into `valid`, `ambiguous`, or `invalid` (with top search suggestions).
- Reports direct inter-entity `links` (e.g., `spells:fireball -> classes:wizard`, `subspecies:elven-lineage-high-elf -> species:elf`).
- Emits `advisories` for structural gaps (e.g., a subclass without its parent class, a subspecies without its parent species) and quotes `feats` prerequisites (`minimum_level`, `feature_named`, `prerequisite_options`) so you can verify eligibility.
- Attaches dataset provenance and CC-BY-4.0 attribution.

### 6. File-Only Fallback (When MCP and CLI Are Unavailable)
If you only have filesystem read tools and cannot run `bin/srd` or connect to `bin/srd-mcp`:
1. Read `dist/cards/INDEX.md` to locate the relevant resource type and facet overview.
2. Read `dist/cards/<type>/<slug>.md` directly.
3. Follow the inline relative Markdown links (`[Name](../<dst_type>/<dst_slug>.md)`) and YAML frontmatter `refs:` list to resolve only the rules you need.

---

## Tool & CLI Quick Reference

| MCP Tool | CLI Equivalent | Purpose |
|---|---|---|
| `srd_search` | `bin/srd search <query> [--type T]... [--limit N]` | Ranked FTS5 search returning compact stubs |
| `srd_get` | `bin/srd get <id> [--depth 0..2] [--max-tokens N] [--inbound] [--rel R]...` | Single-shot token-budgeted resolved bundle |
| `srd_list` | `bin/srd list [--type T] [--filter k=v]... [--limit N] [--offset N]` | Resource catalog or facet-filtered listing |
| `srd_graph` | `bin/srd graph <id> [--direction out\|in\|both] [--depth 1..2] [--rel R]` | Outgoing/inbound cross-reference graph inspection |
| `srd_validate` | `bin/srd validate <id>... [--no-links]` | Batch resolve, check links, advisories & provenance |

- Pass `--format json` on the CLI or `format: "json"` on any MCP tool when structured JSON is preferred over Markdown.
- MCP Resources: read `srd://meta` for provenance/catalog JSON and `srd://card/<type>/<slug>` for a single full Markdown card with YAML frontmatter.
- Database override order: `--db <path>` -> `SRD2024_DB` env var -> `<repo_root>/dist/srd2024.sqlite`.

---

## Stage 2: Neuro-Symbolic Playbook (Deterministic Rules Engine)

Stage 2 layers a deterministic, zero-LLM SRD 5.2 rules engine (`dist/rules.json`, `srd2024.engine`) on top of Stage 1 retrieval. Follow the neuro-symbolic division of labor: **you translate intent and narrate outcomes; Python computes every rule, roll, DC, modifier, and state transition.**

### 1. Inspect Compiled Rules & Coverage Before Assuming Automation
Call `srd_rule(id)` (or `bin/srd rule <id>`) or `srd_rule(coverage=true)` (or `bin/srd rule --coverage`) to check a rule's explicit coverage grade (`full` | `partial` | `narrative`) and `provenance.unmodeled_clauses`:
- **`full`**: All combat/character mechanics are compiled and executed deterministically (all 8 weapon masteries, all 15 conditions, all 38 weapons, all 13 armor/shields, core combat spells & monsters).
- **`partial`**: Core numeric mechanics (attacks, saves, damage, AC/HP, slots) run deterministically while listed `unmodeled_clauses` require GM/agent adjudication.
- **`narrative`**: Exploration/social/divination/utility spells and mundane gear—the engine validates and logs use without inventing mechanics.

### 2. Compile & Validate Characters Deterministically (Never Hand-Calculate)
Instead of calculating AC, HP, saves, weapon bonuses, or 2024 legality by hand, pass a `CharacterBuildSpec` JSON to `srd_compile_character(spec)` (or `bin/srd character <spec.json>`):
- Enforces 2024 Background ASI (`+2/+1` or `+1/+1/+1` restricted to background abilities), point-buy / standard-array, Origin/General/Fighting-Style/Epic-Boon feats & prerequisites, species/subspecies traits, weapon mastery counts, and class spell lists/slots.
- Returns structured `errors`, `warnings` (each `{code, path, message}`), and an authoritative `statblock` ready to feed directly into `srd_encounter`. The statblock includes `class_resources_max` (Second Wind, Action Surge, Lay on Hands pool, Channel Divinity, Arcane Recovery).
- **Magic Initiate spells go in `feat_spells`**, not in `cantrips` / `prepared_spells` (those are class-list only and raise `spell_not_in_class_list`). Use one entry per Magic Initiate pick:
  `{"feat": "magic-initiate", "list": "cleric"|"druid"|"wizard", "ability": "int"|"wis"|"cha", "cantrips": [two cantrips], "spell": "<level 1 spell>"}`.
  - Every pick must be on the chosen list. Repeated picks need different lists. A background-granted pick must use that background's list (Acolyte → Cleric, Sage → Wizard).
  - Feat cantrips don't count toward the class cantrip limit.
  - Error codes: `feat_spells_without_feat`, `feat_spell_invalid_list`, `feat_spell_invalid_ability`, `feat_spell_count`, `feat_spell_not_on_list`, `feat_spell_duplicate_list`, `feat_spell_background_list`, `unsupported_feat_spells`, `invalid_feat_spells`. A pick with no entry warns `feat_spells_unselected`.
  - The statblock gets `feat_spellcasting: [{feat, list, ability, save_dc, attack_bonus, cantrips, spells, free_casts}]`. Its DC and attack bonus come from the feat's ability, not the class's.

### 3. Run Combat Strictly Through `srd_encounter` & Narrate From Output
Drive encounters with structured intents via `srd_encounter` (or `bin/srd encounter`). A refused intent returns `status: "invalid_intent"` with a human-readable `error` and the state unchanged. Engine refusals are messages, not codes.

**Intents** (`actor_id` defaults to the active combatant):

| `type` | Keys |
|---|---|
| `start_encounter` | `seed`, `combatants` (`{id, statblock\|monster, position, side, ...}`), optional `encounter_id`, `bounds`, `terrain` |
| `move` | `to: {x, y}`, `stand_up` |
| `attack` | `target_id`, `weapon` (PC) or `action` + `target_ids` (monster), `offhand`, `two_handed`, `use_mastery` (default true), `cleave_target_id`, `use_sneak_attack` (default true) |
| `cast_spell` | `spell`, `slot_level`, `target_ids` / `target_id`, `destination` (teleports), `origin` / `target_point` / `point` (AoE origin), `as_reaction`, `source` |
| `class_feature` | `feature`: `second_wind` (optional `move_to` at Fighter 5+), `action_surge`, `lay_on_hands` (`target_id`, `mode`: `heal` + `amount`, or `cure_poison`), `preserve_life` (`allocations` or `target_ids`) |
| `dodge` / `dash` / `disengage` | — |
| `doff_shield` / `don_shield` | — (each takes the Action: the Utilize action) |
| `help` | `target_id` (enemy), `ally_id` |
| `reroll` | Heroic Inspiration: rerolls only the d20 of your missed roll, right after the miss |
| `end_turn` | — |

**Rules the engine enforces that agents often get wrong:**
- **Ended encounters:** when at most one side is still standing, the step emits `encounter_ended` (`winner_side`) and a hook. After that every intent except `start_encounter` is refused with "Encounter has ended." A PC at 0 HP making death saves still counts as standing.
- **One spell slot per turn:** a second slotted spell on your own turn is refused. Cantrips, Magic Initiate free casts, and reactions on someone else's turn don't count.
- **Action Surge** gives an extra action that can't be used to cast a spell (the Magic action).
- **Magic Initiate casts:** pass `source: "magic-initiate"`. A spell only the feat knows is cast from the feat even without it.
  - With `slot_level` omitted, the level 1 spell spends a free cast (`feat_free_cast_used`) if one is left. Otherwise it needs a class slot.
  - Free casts recharge only on a Long Rest, so they carry over between dungeon rooms.
- **Shields and Two-Handed weapons:** a PC with a Shield (statblock `shield_ac_bonus` > 0) starts with it donned.
  - While the Shield is donned (`shield_donned: true`), its Two-Handed weapons (bows, Greatsword, Heavy Crossbow) sit in `stowed_weapons`. `weapons` lists only what it can attack with right now. Opportunity Attacks use those too.
  - A Two-Handed attack, or a Versatile one with `two_handed: true`, while shielded is refused: "… needs two hands, and your Shield is donned; doff it first".
  - `doff_shield` (Utilize action) removes the Shield's AC bonus and moves the stowed weapons back into `weapons` (event `shield_doffed`). `don_shield` reverses that (`shield_donned`). `legal_actions.actions` lists whichever applies.
  - PCs without a Shield carry none of these keys.
- **Occupancy:** you can't end a move, teleport, or be pushed into another living, non-Tiny creature's square.
- **Bounds & terrain** (optional on `start_encounter`):
  - `bounds: {min_x, min_y, max_x, max_y}`.
  - `terrain: {walls: [{x, y}], difficult_terrain: [{x, y}], cover: [{x, y, kind: "half"|"three_quarters"}]}`.
  - Walls block movement and line of sight. Cover adds AC and DEX-save bonuses. AoE spells measure line of sight and cover from their point of origin.
- **Weapon masteries** report `mastery_triggered` or `mastery_skipped` (with a `reason`). Push, Sap, Slow, Topple and Vex do nothing to a creature the hit leaves at 0 HP or dead (`reason: "target_down"`, no save rolled); Cleave still triggers.
- **Spell pushes** (Thunderwave: 10 ft on a failed save) report `forced_movement` (`actor_id`, `target_id`, `spell`, `from_pos`, `to_pos`, `distance_ft`, and `stopped_by` / `blocked_by` when cut short). The push is straight away from the caster, after the damage: a creature the spell drops isn't pushed, and it never provokes an Opportunity Attack.

**Reactions are automatic:** the engine makes Opportunity Attacks when a creature leaves a hostile's reach without Disengage (teleporting and forced movement don't provoke), and casts Shield when an attack would hit and +5 AC turns it into a miss. Never send a reaction spell as your own action; it is rejected. Events made inside a reaction carry `"reaction": true`. A Magic Initiate free cast of Shield is used before any slot (`feat_free_cast_used`, and `spell_cast` with `free_cast: true`). A combatant entry may set `reaction_policy` to one of four values: `"auto"` (default) reacts whenever it helps; `"conserve"` spends a slot on Shield only for a hit expected to deal at least 25% of current HP or to drop the target, and keeps the last slot unless the hit would drop it (free casts and Magic Missile always cast); `"manual"` never casts a reaction spell by itself but still makes Opportunity Attacks and Parries; `"none"` never reacts. Any other value (including a non-string) refuses `start_encounter`. An off-turn reaction spell sent with `as_reaction` is accepted only when the state already has a `reaction_window` naming that caster.

**Monster traits that execute** (each monster's `traits_ir`): Pack Tactics, Magic Resistance, Legendary Resistance, start-of-turn auras such as Stench, Death Burst, Regeneration (the at-least-1-HP form), Undead Fortitude, and the Parry reaction. Any other trait, bonus action or reaction is listed in `provenance.unmodeled_clauses` and grades the monster `partial`. Charge riders ("if it moved 20+ feet straight toward the target immediately before the hit…") aren't modeled either. Their extra damage compiles as `conditional: "charge"`, their condition (usually Prone) as `trigger: "on_charge"`, the engine never applies them, and the action is listed as `charge:<action>` (Gore, Ram, Hooves…). The base hit still runs.

- **Stateless vs. session mode:** Pass `state` round-trip (CLI uses `--state` / `--out-state`) OR pass a `session_id` over MCP so `SRDMCPServer` caches the latest `EncounterState` in memory across turns.
- **Narrate faithfully:** Base every tactical narration strictly on the returned `events`, `state_diff`, `legal_actions`, and `narrative_hooks`. Never override or fudge engine math. Pick from `legal_actions`: it lists feat spells and drops slotted spells once your slot for the turn is spent.

### 4. MCP Discovery Mode & Rules Path Override
- Connect via **`bin/srd-engine-mcp`** (or `bin/srd-mcp --engine`, or env `SRD2024_ENGINE=1`) to advertise all **8 MCP tools** (`srd_search`, `srd_get`, `srd_list`, `srd_graph`, `srd_validate`, `srd_rule`, `srd_compile_character`, `srd_encounter`) plus `srd://rules/coverage` and `srd://rule/<type>/<slug>` resources.
- Default `bin/srd-mcp` keeps Stage 1 5-tool discovery in `tools/list` while still accepting `tools/call` for all 8 tools.
- Rules IR override order: `--rules <path>` -> `SRD2024_RULES` env var -> `<repo_root>/dist/rules.json`.

### Stage 2 Tool & CLI Quick Reference

| MCP Tool | CLI Equivalent | Purpose |
|---|---|---|
| `srd_rule` | `bin/srd rule [<id>] [--coverage]` | Inspect compiled Rules IR or global coverage summary |
| `srd_compile_character` | `bin/srd character (<spec.json> \| --spec <json>)` | Validate & compile a 2024 PC spec into a derived statblock |
| `srd_encounter` | `bin/srd encounter (--intent <json> \| <payload.json>) [--state S] [--out-state O]` | Advance a deterministic SRD 5.2 encounter step |

---

## Stage 3: Multi-Agent Tabletop & Eval Arena

Experimental: arena scoring and isolation fixes are in progress. Do not run the arena or srd-mcp --arena with a model API key set in your environment.

Stage 3 layers a deterministic, partial-observability **Multi-Agent SRD 5.2 Tabletop & Model Evaluation Arena** (`src/srd2024/arena/`) on top of Stage 2. Every PC is compiled through `compile_character()` and every move, attack, mastery, spell, concentration save, and death save is adjudicated strictly by `combat.step()`—drivers only emit structured intents, rationales, and private party `table_talk`.

### 1. Scenarios, Dungeons & Drivers (`bin/srd-arena` / `bin/srd arena`)
Both `bin/srd-arena <subcommand>` and `bin/srd arena <subcommand>` expose identical subcommands and 1:1 JSON parity:
- **Built-in scenarios:** `goblin-ambush` (Tier 1, L1), `crypt-of-ghouls` (Tier 2, L5), `wyrmling-lair` (Tier 2, L5 fire-immune lair), and `ruined-keep` (Tier 2, L5, bounded map with walls, cover and difficult terrain). Custom scenario JSON files work too.
- **Adventuring-day dungeons:** `ashfall-keep` (3 rooms). The party carries HP, slots, class resources, free casts and conditions between rooms, with optional inter-room Short Rests (Hit Dice, Arcane Recovery, and short-rest class resources). See `docs/M6-DUNGEON-SPEC.md`.
- **Offline deterministic drivers (zero network):** `heuristic-tactical`, `greedy`, `random`, `replay`.
- **Live LLM drivers (pure stdlib, no SDKs):**
  - `openai-compat:<model>`: any OpenAI-style endpoint via `--api-base` / `--api-key-env`.
  - `openai:<model>`: `OPENAI_API_KEY`.
  - `xai:<model>`: `XAI_API_KEY`.
  - `anthropic:<model>`: Messages API, bills API credits. Uses `ANTHROPIC_API_KEY`, else `ANTHROPIC_AUTH_TOKEN`, else the `ant auth login` sign-in.
  - `claude-code:<model>`: the Claude Code CLI on a claude.ai Pro/Max login, with no API billing.
  - `gemini:<model>`.
  - `typesafe:<model>`: TypeSafe Jev, party seat only.

### 2. Quantitative Evaluation & Deterministic Trace Replay
- Every match produces a `MatchScorecard` (`0–100`) combining `outcome_score` (35%), `rules_legality_score` (25%), `tactical_score` (25%, including immunity discipline & mastery execution), and `coordination_score` (15%, including zero friendly-fire, party `table_talk`, focus-fire, and ally support) into `composite_score`.
- **Productive turns:** legality, tactical and coordination are scaled by `contribution`, the share of active turns that were productive. A turn is productive if it:
  - attacked;
  - cast a spell that changed something;
  - used a class feature that healed, revived or ended a condition;
  - or used a Help that set up an ally's hit.

  Healing at full HP, duplicate buffs, a bare Action Surge, and talk on idle turns earn nothing.
- Save any match transcript via `--out-trace <path>` and verify deterministic replay via `bin/srd-arena replay <trace.json>` (dungeons: `--out-trace` on `dungeon`, then `dungeon-replay`). **Judge it by `deterministic_match` (and exit code 0), not by `status` or the digests:** a replay that diverges still reports `"status": "ok"`, and the two digests can match for a tampered trace. Only `deterministic_match: false` (exit 1, plus a `diffs` list naming the action) catches the difference.
- **Per-turn intent cap:** a turn takes at most `max_actions_per_turn` intents (default 6) before an automatic `end_turn`. Since #117, accepted `move` intents don't count toward it (the trace's `config.action_cap_counts_moves` is `false`). Moves are bounded separately by `MAX_MOVE_SEGMENTS_PER_TURN` (12), so two moves plus Extra Attack plus Action Surge fit in one turn. A trace without the key (recorded before #117) replays with the old rule, where every intent counts.
- **Paid benches are capped, and the cap fails closed.**
  - `bench --budget-usd N` needs `--budget-ledger PATH`. Create the ledger once with `--budget-ledger-init`, and share it across parallel benches.
  - Every paid match reserves its per-match limit (`--budget-match-usd`, else a per-model default) before it starts: the contender's limit, plus the enemy's if `--enemy-agent` is a paid LLM.
  - A paid contender with no known price needs `--price MODEL=IN/OUT` (USD per million tokens). `claude-code:` is priced at 0.
  - A contender stops cleanly (`aborted_contenders`) when it runs out of credits or budget. Use `--matches-jsonl` to keep finished matches.
  - A paid LLM `--enemy-agent` is priced and metered too:
    - It needs a price (`--price MODEL=IN/OUT` if it has no default) and a per-match cap (`--budget-match-usd`, else a per-model default). Without them the bench refuses to start.
    - A paid match reserves the contender's limit plus the enemy's, in one reservation. Match rows report `cost_usd` and `enemy_cost_usd`.
    - If the enemy runs out of credits or goes over its match cap, every remaining contender stops with `enemy_<reason>`, and the aborted match is settled in the ledger.

### 3. Stage 3 MCP Discovery Mode (`--arena` / `SRD2024_ARENA=1`)
- Launch **`bin/srd-mcp --arena`** (or set `SRD2024_ARENA=1`, or `bin/srd-engine-mcp --arena`) to advertise all **11 MCP tools** (5 Stage 1 + 3 Stage 2 + 3 Stage 3: `srd_arena_scenarios`, `srd_arena_run`, `srd_arena_bench`) plus `srd://arena/scenarios`.
- Default `bin/srd-mcp` keeps the 5-tool Stage 1 lock and `bin/srd-engine-mcp` / `--engine` keeps the 8-tool Stage 1+2 lock. **Stage 3 tools and resources exist only in arena mode:** without `--arena`, `tools/call` on `srd_arena_*` returns `Unknown tool` and `resources/read` on `srd://arena/scenarios` returns `Unknown resource URI`. (Stage 2 tools are still callable from the default launcher.)
- **Paid LLM drivers are off by default over MCP:** `srd_arena_run` / `srd_arena_bench` with any live LLM agent fail unless the server was started with `--arena-allow-llm` (or `SRD2024_ARENA_ALLOW_LLM=1`). The CLI (`bin/srd-arena`) has no such gate.

### Stage 3 Tool & CLI Quick Reference

| MCP Tool | CLI Equivalent (`bin/srd-arena` or `bin/srd arena`) | Purpose |
|---|---|---|
| `srd_arena_scenarios` | `bin/srd-arena scenarios` | List built-in SRD 5.2 arena scenarios |
| `srd_arena_run` | `bin/srd-arena run <scenario_or_json> [--party-agent A] [--enemy-agent E] [--seed N] [--out-trace P] [--force]` | Run a deterministic multi-agent match + scorecard |
| `srd_arena_bench` | `bin/srd-arena bench [--scenarios S] [--agents A] [--enemy-agent E] [--seeds 1,2,3] [--out-json P] [--matches-jsonl P] [--budget-usd N --budget-ledger P]` | Run a multi-seed / multi-scenario leaderboard benchmark |
| *(CLI replay)* | `bin/srd-arena replay <trace.json>` | Replay a saved transcript; judge it by `deterministic_match` and exit 0, not by `status` or the digests |
| *(CLI only)* | `bin/srd-arena dungeons` / `dungeon <id> [--no-short-rest] [--out-trace P]` / `dungeon-replay <trace.json>` | List, run, and replay multi-room adventuring days |

---

## Stage 4: Human-in-the-Loop Interactive Play & Adversarial QA

Stage 4 extends the SRD 5.2 pack with interactive human-in-the-loop tabletop play and automated adversarial engine verification (strictly Python 3.11+ stdlib, zero external dependencies):

- **Interactive Play (`bin/srd-arena play` / `bin/srd arena play`):** Join any built-in or custom scenario with an ASCII 5-ft battlefield HUD. Opposing observations and menus use HP bands and do not include the other side's exact HP, temporary HP, AC, save DC, or spell slots. Numbered legal action menus, tactical shortcuts (`e`, `move <x> <y>`, `stand`, `say <msg>`, `save`, `quit`), and optional natural-language intent translation (`--nl-driver <spec>`). The `human` driver exists only in interactive play. Checkpoints hold RNG state and exact HP for the player's own resume; `--resume` takes drivers from the current command, and `--save` / `--out-trace` will not overwrite a file without `--force`.
  - Control one PC alongside AI companions (`--as pc-bram`), the whole party (`--as party`), the enemy side (`--as dm`), or mix arbitrary seats (`--seat pc-aldric=human --seat pc-lyra=heuristic-tactical`).
  - Pause/resume mid-match with `--save <checkpoint.json>` / `--resume <checkpoint.json>` and export deterministic traces via `--out-trace <trace.json>` (verifiable with `bin/srd-arena replay`).
  - **Reactions for your seats (#129b, #159):** `play`, `dungeon-play`, and `bin/srd-web` accept `--human-reactions manual|conserve|auto|none` (default `manual`), and the Custom Builder exposes the same `human_reactions` selector in `POST /api/builder/launch` (preserved across `/api/restart` and `/api/builder/edit`). It sets each human seat's `reaction_policy` (values as in **Reactions are automatic** above): `manual` never casts Shield for you while Opportunity Attacks and Parry still happen; every AI seat in an interactive session uses `conserve`. The policies go into start entries and `initial_state` (with `config.human_reactions` in single-encounter and dungeon traces), so `replay` and `dungeon-replay` rebuild them, `/api/state` surfaces `human_reactions` and `view.self.reaction_policy`, and both terminal and web HUDs show `Reactions: <policy>`.
  - **AI DM / Narrator (`--narrator <spec>`, `--dm-style classic|terse|cinematic`, #179):** `play`, `dungeon-play`, and `bin/srd-web` accept an optional pluggable narrator (`offline` for zero-network deterministic prose, or a live LLM spec such as `anthropic:<model>`, `openai:<model>`, `xai:<model>`, `gemini:<model>`, `openai-compat:<model>`, or `typesafe:<model>` with bounded single-shot timeouts and transparent fallback to `offline`). Narration is a pure read-only sidecar over already-adjudicated engine outputs: it never mutates combat state, RNG, legal actions, or trace digests (`replay` / `dungeon-replay` parity is byte-identical), respects partial observability (never leaking hidden enemy HP/AC/DC/slots), and scrubs secrets before output. On CLI, `[DM]` lines stream to `output_fn` (`stderr` under `--format json`, keeping `stdout` pure JSON); in `bin/srd-web`, narration streams non-blockingly into the **DM Chronicle** panel via `/api/state` (`features.narrator`, `dm_style`, `narration`, `narration_next`, `narration_pending`), with launch-locked settings.
  - With `--nl-driver`, the trace keeps what the player typed: `player_input` and `nl_driver` on the action (or on its violation, if the engine rejected the translated intent), and `nl_driver` on `rejected_inputs` rows the translator declined. Replay ignores both. Traces and checkpoints are secret-scrubbed when they're written. Every free-text string (talk, rationales, `player_input`, `rejected_inputs`, violations, blackboard) is scrubbed, except the engine state, action `intent`, `events`, `state_diff`, scorecard and digest. The `say` echo and the HUD are scrubbed too. Redacted to `[REDACTED]`: labelled secrets (`api_key=`, `token:`, `Authorization`, `Bearer …`), `sk-…`, `AIza…`, GitHub (`ghp_…`, `github_pat_…`), AWS key ids (`AKIA…`/`ASIA…`), Slack (`xox?-…`), JWTs, and any 32+ character run mixing upper case, lower case and digits (hex digests are left alone). It's pattern-based, so other secret shapes can get through: don't paste credentials at the prompt.
  - **Round cap per room (#164):** each dungeon room can set `max_rounds`, and a dungeon can set a top-level `max_rounds` default. A room's own value wins, then the dungeon's, then the default: 10 in dungeon JSON, 12 in the Custom Builder. The builder's `POST /api/builder/launch` takes the same optional top-level `max_rounds` (1–50). Values must be integers >= 1; the builder also caps them at 50. An explicit run-level `--max-rounds` still overrides every room. Each room's trace records the cap it ran with at `rooms[i].config.max_rounds`.
  - `bin/srd-arena dungeon-play <dungeon>` plays a multi-room dungeon the same way and prompts for Short Rests between rooms. `dungeon_trace` (`schema_version: "5"`) records per-seat controllers in `config.seats` (`{combatant_id: controller}`) as well as accurate `config.party_driver` / `config.enemy_driver` (a string when uniform, or a per-seat map when mixed, e.g. `"human"` alongside AI seats), and dungeon reports, `dungeon-replay`, and `#/replay` display which seats were human-controlled.
- **Browser Tabletop (`bin/srd-web [scenario] [--dungeon D] [--builder] [--save-build P]`):** the same seats, drivers, checkpoints and traces as `play`, on a local web page.
  - It binds `127.0.0.1` only. Open the printed URL: every `/api/` call needs the per-launch token in its `#token=` fragment.
  - With no scenario (or with `--builder`) it opens the **Custom Builder**: a party of up to 6 PCs from 12 class presets at L1–10, or custom specs; up to 18 combatants from the 341-monster catalog; parametric maps; and 2024 XP budget feedback.
  - Builder builds can be downloaded as runnable `ScenarioSpec` / `DungeonSpec` JSON (`Export JSON` via `POST /api/builder/export`, or `GET /api/builder/export` for the last launched build), loaded back into the lobby (`Import JSON` via `POST /api/builder/import`, server-validated with `#21` caps), or written automatically on launch via `--save-build <path>` (won't overwrite without `--force`).
  - Builder games default to offline AI drivers (`heuristic-tactical`, `greedy`, `random`). To opt in live LLM companion or enemy seats without ever exposing keys or URLs to the browser (`#21`, `#180`), pass `--llm-profile <id>=<provider>:<model>[;base=...][;key_env=...][;temp=...][;label=...]` (repeatable) and/or `--allow-local-llm` (`--local-llm-base` loopback-only, default `http://127.0.0.1:11434/v1`, optional `--local-llm-model`). The server exposes only opaque `llm:<slug>` profiles and persona presets in `GET /api/builder/catalog`; per-PC seat driver, persona, and voice note persist across `Edit & Rerun`, carry bounded party-safe memory across dungeon rooms and Short Rests, and surface live thinking/fallback status via `/api/state` `seat_activity`. In local play, provider errors fall back to `heuristic-tactical` without breaking replay digests; under `--gateway`, `ProviderUnavailable` and `MatchBudgetExceeded` abort the run instead and report `end_run` (`cap_reached` only for `out_of_credits`, otherwise `error`).
  - On a party seat, a party card or token opens a read-only character sheet (`GET /api/sheet?id=<pc>`); the Short Rest screen shows each PC's resources and the expected Hit Dice healing; number keys pick Legal Actions rows. A DM seat gets no party sheets (403).
  - **Hosted-playtest gateway mode (#181):** `--gateway --public-origin https://<host>` runs `srd-web` as one tester's child behind the playtest gateway. Local use is unchanged.
    - **Binding and checks:** it still binds 127.0.0.1 only. The public origin is added to the Host/Origin allowlist, case-insensitively.
    - **Token:** the bearer comes from `$SRD_WEB_TOKEN` (32+ URL-safe characters). The gateway holds it and injects it, so the page has no `#token`, and the server never prints it. The page sends the gateway's session cookie with same-origin requests for routing. The gateway strips that cookie before forwarding.
    - **Health check:** `GET /healthz` answers `{"ok": true}` without a token, but the Host check still applies.
    - **Required flags and paths:** `--trace-dir` and `--save` are required. `--resume P --save P` (the same file) needs no `--force`. SIGTERM pauses and saves, then exits.
    - **Refused flags:** `--out-trace`, `--save-build`, `--api-base`, `--api-key-env`, `--nl-driver`, `--allow-local-llm`, `--local-llm-base`, `--local-llm-model`, `--llm-profile` endpoints/keys (`base=`/`key_env=`), and any direct-provider `--narrator` (only absent, `--narrator offline` or `--narrator broker` is allowed). An LLM seat must be `openai-compat:<model>` or a registered `llm:<slug>` from `--llm-profile <id>=openai-compat:<model>` (no `base=`/`key_env=`).
    - **LLM runs:** before each run with an LLM seat, srd-web asks the broker for a run pass: `POST $SRD_BROKER_URL/runs` with `$SRD_BROKER_CHILD_KEY`. It returns a `run_id`, a run-scoped bearer and an OpenAI-compatible `base_url`; no provider key ever reaches srd-web. Offline runs never call the broker, unless `--narrator broker` (see below).
    - **AI DM in hosted sessions (`--narrator broker`, #217):** only valid with `--gateway`. Every narrator model call goes to the broker's OpenAI-compatible chat endpoint on the current run's pass (base_url plus run bearer), never with a key of its own. The broker pins the model, clamps `max_tokens` (the narrator asks for 1024) and meters each call against `per_run_usd`, `per_tester_day_usd` and `global_day_usd`, so narration shares the run's budget with the LLM seats.
      - **Offline-seat runs:** with `--narrator broker`, a run with only offline seats asks for a pass too, because it makes paid calls.
      - **Fail closed:** when the broker refuses or can't be reached, an offline-seat run still plays, with offline narration. An LLM-seat run is refused as before. With no pass, after a refused pass (401, 402 cap reached or run ended, 403), or on any other call failure, the beat is offline narration (`source: "offline"`). After a refusal, nothing is called again until the next pass. A narrator failure never errors the game.
      - **Queued beats:** queued beats get up to about 18 s to use the pass before it ends.
    - **Trace files:** traces are written to `<trace-dir>/<run_id>.trace.json`, or `offline-<n>.trace.json` for offline runs. The end of a run is reported to `POST /runs/<run_id>/end`.
    - **Refusals:** a 402 (`no_tokens`, `feedback_required`, or `cap_reached` mid-run) ends or locks the run cleanly. `/api/state` then reports it in `gateway.lock` (`gateway` is `null` locally).
    - **Feedback panel:** after an AI run, the page shows a feedback panel. It needs 3 ratings (`fun`, `clarity`, `ai_quality`, each 1–5), 80+ characters of free text, and an answer to one question about a real decision in that run's trace. The gateway serves the panel's data at `/gw/feedback/pending` and accepts submissions at `/gw/feedback`.
    - **Shared helpers:** `srd2024.arena.playtest_feedback` provides `pick_decision_question(trace, run_id)` and `validate_feedback(payload, question)`. Both are pure and deterministic, and treat the trace as hostile input.
  - When a match or multi-room dungeon finishes, the finish panel offers unified actions: **Export trace** (`GET /api/trace`), **Replay** (opens the finished trace directly in the shared `#/replay` viewer), **Play again** (`POST /api/restart`, re-running the same launch scenario or dungeon cleanly), and—for Custom Builder runs—**Edit & Rerun** (`POST /api/builder/edit`, also available after pause/error, returning to the Builder lobby pre-populated with the exact party, rooms, terrain, monsters, and settings). Finished dungeon runs without `--out-trace` are automatically secret-scrubbed (via `scrub_trace_text`) and saved under the gitignored, unpublished local `traces/` directory (or `$SRD_AUTO_TRACE_DIR` if set).
- **Deterministic Simulation Testing (`bin/srd-dst`):** Runs seeded stateful fuzzing across scenarios and adversarial intents, checking universal SRD 5.2 invariants after every `step()` (HP/slot bounds, concentration/condition rules, occupancy, immutability, RNG monotonicity, and 100% seed determinism).
- **AST Mutation Testing (`bin/srd-mutate`):** Runs isolated, non-destructive AST mutation campaigns against `src/srd2024/engine/{dice,character,combat}.py` to measure test suite fault-detection strength without modifying repository files.

### Stage 4 CLI Quick Reference

| CLI Surface | Purpose |
|---|---|
| `bin/srd-arena play <scenario> [--as pc\|party\|dm] [--human-reactions P] [--seat id=spec]... [--narrator S] [--dm-style classic\|terse\|cinematic] [--save P] [--resume P] [--nl-driver S] [--out-trace T]` | Play interactively alongside or against AI agents with optional AI DM narration (also `bin/srd arena play`) |
| `bin/srd-arena dungeon-play <dungeon> [--as ...] [--human-reactions P] [--seat ...] [--narrator S] [--dm-style ...] [--no-short-rest] [--out-trace T]` | Play a multi-room adventuring day interactively with optional AI DM narration |
| `bin/srd-web [scenario] [--dungeon D] [--builder] [--save-build P] [--as ...] [--human-reactions P] [--seat ...] [--llm-profile ...] [--allow-local-llm] [--narrator S] [--dm-style ...] [--save P] [--resume P] [--out-trace T] [--port N]` | Browser tabletop, Custom Builder, and DM Chronicle panel on 127.0.0.1 |
| `bin/srd-web --gateway --public-origin https://<host> --trace-dir D --save P [--resume P] [--llm-profile id=openai-compat:<model>] [--port N]` | One tester's child process behind the hosted-playtest gateway (#181); still 127.0.0.1 only |
| `bin/srd-gateway --config C serve [--bind A] [--port N]` | Hosted-playtest gateway (operators only, #182): invites, sessions, one `srd-web --gateway` child per tester, the model broker and spend caps. Binds 127.0.0.1 unless `--bind` says otherwise |
| `bin/srd-gateway --config C invite <handle>` / `revoke <handle>` / `kill on\|off` / `status` | Single-use invite link; revoke a tester; kill switch (every route 503, all children stopped; `off` resumes a running gateway); testers, tokens and today's spend |
| `bin/srd-gateway --config C calibrate [--runs N] [--scenario S] [--seed N] [--max-tokens N] [--provider-api openai\|gemini] [--stream]` | Measure what a real LLM-seat run costs (#191); see below. `--provider-api` / `--stream` override the config's upstream wire format for this run only (#190) |
| `bin/srd-gateway --config C purge [--dry-run]` | Apply the retention policy now: traces and feedback once `retention.after_playtest_days` (30) have passed since `retention.playtest_end`, and audit lines older than `retention.audit_days` (90). It also runs hourly (#190) |
| `bin/srd-dst [--seeds N] [--max-steps M] [--format markdown\|json]` | Run deterministic simulation & invariant fuzzing over `srd2024.engine` |
| `bin/srd-mutate [--target dice\|character\|combat\|all] [--limit N] [--format markdown\|json]` | Run isolated AST mutation testing on the rules engine |

**Gateway config (#190).**
- **`provider.auth`:** `"bearer"` (the gateway reads the key from `api_key_env` or `api_key_file`) or `"none"` (a platform connector such as a Sprites connector attaches it upstream; no key setting is allowed and no Authorization header is sent).
- **`provider.api`:** `"openai"` (`POST {base_url}/chat/completions`) or `"gemini"` (native `POST {base_url}/v1beta/models/{model}:generateContent`, or `:streamGenerateContent?alt=sse` with `provider.gemini_stream: true`). With `gemini`, `usageMetadata` is settled with thoughts billed as output and `cachedContentTokenCount` at the cached price. Children speak the OpenAI-compatible broker contract either way.
- **`client_ip_header`:** names the one header a platform probe proved its proxy overwrites. X-Forwarded-For, Forwarded and other forgeable chains are refused. Unset, the TCP peer is used. `/i/` also has a global limit (`limits.invite_global_per_hour`) persisted in SQLite.
- **`retention`:** `{playtest_end, after_playtest_days, audit_days}`.
- **`narrator` (#217):** `"off"` (default; children get no `--narrator`), `"offline"`, or `"broker"` (children run `--narrator broker`: the AI DM, metered by the caps). If the key is set, `srd_web_cmd` must not also pass `--narrator`.
- **`caps`:** `per_run_usd` defaults to **1.00** (it was 0.50 before #215), `per_tester_day_usd` to 2.00 and `global_day_usd` to 25.00. Values must satisfy `per_run_usd <= per_tester_day_usd <= global_day_usd`. The Sprite example config starts `global_day_usd` at 2.00 until calibration.
- **Invite redeem (#213):** `GET /i/<code>` redeems once and answers **200** with a fixed "You're in" page, not a redirect. The page sets `__Host-srdpt` (`Secure; HttpOnly; SameSite=Strict; Path=/`), then a same-origin script (CSP `script-src` by SHA-256 hash, no `unsafe-inline`) calls `location.replace('/')`. A **Continue** link to `/` is the fallback. Headers: `Cache-Control: no-store`, `Referrer-Policy: no-referrer`. The code is never reflected. Invalid, expired and used codes all get the same 404.
- **Session cookie parsing (#213):** only `__Host-srdpt` is read, across every `Cookie` header. Foreign or malformed cookies, such as the Sprites url-auth login cookie, are skipped. The session is refused (401 "Invite needed") when the Cookie headers together exceed 16 KiB, the session cookie appears twice, or its value isn't a URL-safe secret.
- **Access log (#213):** one stderr line per request to `/` or an authenticated route: `srd-gateway access: route=root|app|gw status=N session_cookie=y|n valid=y|n`. `/i/` and `/healthz` aren't logged. There are no cookie values, codes, paths or IPs.

**`srd-gateway calibrate`** runs `--runs` (1–10, default 3) real LLM-seat matches of `--scenario` (default `goblin-ambush`; seeds start at `--seed`, default 1) through the gateway's own broker. That's the path a tester's run takes: a run pass, then every model call through the broker's chat endpoint (model pinned, `max_tokens` clamped to `--max-tokens` or `provider.max_tokens`, no tools). It **spends real budget through the existing broker caps**: per run, per tester per day, and the **global day cap**. A spent cap refuses the run, and the report says so. The figures it prints (calls, prompt, output and cached tokens, and USD per run, plus totals and mean) are **ledger-settled**: they come from the gateway's own call records, priced from provider usage. Check them against the provider's billing before changing `pricing` or `caps.per_run_usd`. Each run uses a throwaway operator tester (no invite, no tester slot, no feedback owed), **revoked when the run ends**, even if the run fails. Exit 0 only when every run completed. Don't run it without the operator's OK on the spend.

### AI DM visibility (fog of war, #221)

`srd2024.dm.visibility.VisibilityService(module, party_ids)` computes what each party member sees during exploration. v1 is line of sight only (no light, darkvision, partial-cover detail or hidden-creature detection).
- **Sight:** a tile is `visible` iff engine `has_line_of_sight(viewer, tile, engine_terrain(module, object_states))` holds and Chebyshev `distance_ft <= settings.sight_range_ft` (120). Wall tiles the ray reaches are visible. Closed doors act as walls. Blinded, unconscious or 0 HP viewers see nothing (they still get their own token).
- **Memory:** tiles go hidden -> visible/remembered and never back. `settings.shared_memory` (default true) shares seen tiles and last-known object states across the party. `reveal(viewer_ids, tile_ids, event_id)` adds layout only (no objects).
- **Payloads:** `update(event_id=, turn=, tokens=[every creature], object_states=)` returns `{viewer_id: VisibilityDelta}` only for viewers whose view changed, plus `"table"` (union of party sight and memory, player-safe). `tiles_changed` lists known tiles whose terrain or blocks flags changed (a door seen opening or closing); a remembered door keeps its last-known flags until seen again. Tokens show only on visible tiles. Every token carries `hp_band` (unhurt, hurt, bloodied, down); only party tokens add `hp`/`hp_max`. Objects carry id, kind, pos, state, name and actions, never story, contents, links, DCs, tools or `hidden: true` objects.
- **Snapshots and state:** `snapshot(viewer_id)`, `table_snapshot()`, `dm_snapshot()` (DM scope only, never to a player), `to_state()` / `VisibilityService.from_state(module, state)` (deterministic JSON). Queries: `visible_tile_ids`, `can_see`, `party_can_see`, `seen_by_anyone`, `tile_state`.

## AI DM: Interactive Objects (#223)

`srd2024.dm.objects` resolves module objects of kind `door`, `lever` and `container` in exploration (traps, mechanisms and improvised actions are deferred). It is pure and deterministic: `resolve_object(module, obj_state, intent, *, actor, actor_pos, can_see, budget, rng, event_id, in_combat=False, known=None)` returns `(ObjectResult | ObjectRejection, new_obj_state)` and never mutates its inputs; a rejection draws no dice and leaves the state unchanged. Helpers: `initial_object_state`, `give_starting_items`, `actor_from_combatant`, `object_views_for` (player-safe `ObjectView`s; hidden objects are skipped), `blocking_states` (input for `module.engine_terrain`), `is_rejection`.

- **Rejection reasons, checked in this order:** `not_your_turn` (intent `actor_id` isn't the acting actor), `unknown_object` (missing or hidden: same reply, so a hidden object is never confirmed), `not_visible` (only for an object the party already knows, via the optional `known(oid)` callback; an unseen, unknown object gets `unknown_object`), `out_of_reach` (more than 5 ft, Chebyshev), `bad_action`, `barred` / `locked` (the object is in that state and the action isn't allowed from it), `wrong_state`, `missing_tool` (the tool item must be in `obj_state.items[actor_id]`), `no_uses_left`, `insufficient_actions`, `in_combat` (object actions are exploration-only in v1). `detail` is a fixed player-safe line. A malformed object definition or object state (bad check, dc, dice, hp, threshold, links, items and so on) is `bad_action`, checked before any roll; dice are never substituted. Every cost key above 0 (`action`, `movement_ft`) needs a budget key at least that large, or the intent is `insufficient_actions`.
- **Checks:** d20 + ability modifier, + proficiency bonus when proficient in the skill or the action's tool. The engine records no tool proficiencies, so `actor_from_combatant` makes only rogues proficient with Thieves' Tools. No natural-20 auto-success.
- **Damage (bash):** the action's dice + ability modifier, minimum 1, no attack roll against AC in v1. Damage below `damage_threshold` does nothing (`on_failure`); any damage takes `on_success` (noise). At 0 HP the object takes its `on_break` state.
- **Effects:** links fire only on success and only from their `from_states`; a link to a hidden object still applies but is left out of `linked_effects`. `secrets_revealed` lists only first-time reveals (in a session, `exploration` also drops any already revealed by a talk, scene or choice fallback before it builds the event and hooks, #234), and given items leave the object, so one-time payloads never repeat. Every attempt uses one of a limited (`once` / N) action's uses. `sight_changed` / `move_changed` report a flip in `blocks_sight` / `blocks_move` on the object or a linked one.

---

## AI DM: contracts and module format (I1, in progress)

The AI DM work (#219) adds a non-combat layer around the combat engine in `src/srd2024/dm/`. The long form of everything here is `docs/dm/CONTRACTS.md`.

- **Contracts:** `srd2024.dm.contracts` holds the frozen shapes.
  - The hook vocabulary is `scene_enter`, `encounter_start`, `secret_revealed`, `object_used`, `arc_stage_changed`, `choice_prompt`, `resolution`, `retreat` and `party_status`. Each hook's payload has a fixed set of keys, given by `hook_fact_keys(hook)`.
  - The DM layer emits only `arc_stage_changed` and `choice_prompt`, through `DMHookEmit` (`hook`, `scope`, optional `viewer_ids`, `payload`). A `choice_prompt` must name a module choice. The engine never emits `choice_prompt` itself.
  - Exploration intents are `move`, `talk`, `interact`, `scout`, `choose`, `retreat` and `wait`.
  - `scout` carries `toward` (an id) and an optional `toward_kind` (`exit` or `room`). When `toward_kind` is absent and the id is exactly one of an exit or a room, that kind is inferred, so a trace that omits the field still replays. `bad_action` (`"You can't look that way."`) is returned when the id is both an exit and a room and no kind was given, and when a given kind does not match the id. An unknown id with no kind is not this rejection; the engine still refuses it as not an exit or a room. The detail does not say which kind the id is.
  - `interact` wraps an `ObjectIntent`. If `actor_id` and `object.actor_id` both exist and differ, `screen_exploration_intent` returns the existing `bad_action` rejection (`"You can't do that with it."`) before any die is rolled. The state and the RNG index stay unchanged. Leaving `object.actor_id` out is not this rejection.
  - `EngineEvent.type` is the closed `EngineEventType` str enum (every combat event type, plus `session_started`, `mode_changed`, `moved`, `talked`, `object_result`, `scouted`, `choice_made`, `retreated`, `waited`, `dm_hook`). JSON stores the plain string. `validate_engine_event` rejects an unknown type and does not rewrite the event. There is no `object_rejected` event type; a refusal is an `ObjectRejection`.
  - `PlayerView` also carries `active_actor_id`, whose turn it is.
- **Object results:** an `ObjectResult` is DM scope. Players get `PlayerObjectResult`, from `player_object_result()`, which has no DC, no object HP and no linked effects.
  - Flags on an `ObjectResult`: `noise` (may alert creatures), `sight_changed` and `move_changed` (an object's `blocks_sight` or `blocks_move` changed, so fog was recomputed), and, on the player form, `broke`.
  - Each object state declares `blocks_move` and `blocks_sight`. A state that blocks either acts as an engine wall.
- **Object rejection codes:** `unknown_object`, `not_visible`, `out_of_reach`, `bad_action`, `wrong_state`, `locked`, `barred`, `missing_tool`, `no_uses_left`, `insufficient_actions`, `not_your_turn` and `in_combat`.
  - `bad_action` is also the gate's answer for an interact actor mismatch and for a bad scout target (see above). On a rejection, state doesn't change, and the gate does not draw from the RNG.
  - The detail text is player-safe and never names a hidden object or secret. A hidden object is reported as `unknown_object`.
- **Tokens:** enemy and neutral tokens carry `hp_band` only. Only party tokens (`PartyTokenView`) carry `hp` and `hp_max`.
- **Narrator modes:** `off`, `offline` (template) or `broker` (an LLM through the gateway). Game state is identical in all three.
- **Modules:** `srd2024.dm.module.load_module(path|dict)` validates a `srd2024.dm.module/1` document and raises `ModuleError` listing every problem. `validate_module` returns the list and never raises.
  - Critical secrets need two reveal paths plus a `fallback`.
  - `endings` (`on_retreat`, `on_defeat`) must be wired, and every resolution must be used.
  - The original test module is `load_fixture()` ("The Lamplighter's Vault").
- **Rules for agents:** the engine resolves everything, and the DM layer only narrates.
  - Hook payloads carry ids, never story or secret text.
  - The only exception is a choice's `prompt` and option `label`s, which are player-facing.
  - Never put any of these into a player-facing payload: a module's `story`, `secrets[].text` or `hook`; object `contents`, links or DCs; enemy HP numbers; or any hidden object, tile or token.

## AI DM: Exploration Turn Loop (#220)

`srd2024.dm.exploration` runs a module (`srd2024.dm.module`) outside initiative and hands fights to `combat.step`. It's a library only, with no CLI yet.

- **API:** `new_session(module, party, seed, rules)` (party: `[{seat_id, prefab_id, seat: "human"|"ai", policy?}]`), `step_exploration(state, intent, rules)` (pure; returns `status`, `error`, `state`, `events`, `hooks`, `deltas`, `mode`), `emit_dm_hook(state, DMHookEmit)`, `player_view` / `table_view` / `dm_view`, `build_trace`, `replay_exploration(trace, module, rules)`, `play_fixture_script(rules)`.
- **Turns:** round-robin over the conscious party in seat order. Each intent ends the actor's turn:
  - `move`: up to 30 ft with engine pathing. Closed doors are walls.
  - `talk`: to a cast member in view and in the same room. Text is at most 500 chars, recorded verbatim and never interpreted.
  - `interact`: an ObjectIntent, with a budget of one action.
  - `scout`: `toward` an exit or room id. It reports only what line of sight shows.
  - `choose`: answer the open choice. Refused when no choice is open.
  - `retreat`: through a `leaves_module` exit. The actor walks there first if it's within 30 ft.
  - `wait`.
- **Refusals:** a malformed intent, the wrong actor, or an object rejection returns `status: "invalid_intent"`. The state is unchanged and the turn isn't used. Object rejections also carry `rejection`, whose `reason` is an ObjectRejectionReason such as `out_of_reach`, `barred` or `missing_tool`. An object the party has never seen answers `unknown_object`. `error` never names another creature or object (a wrong turn is "It isn't your turn."); DM-only detail goes in `dm_error`.
- **Encounters:** an `enter_room` encounter starts when a party member's move ends inside its room. Line of sight doesn't trigger it.
  - In combat, send normal combat intents (`attack`, `move`, `cast_spell`, `end_turn`, ...). Combatants who can't act are auto-ended.
  - A party win returns to exploration. HP, conditions and resources carry over, and dead enemies are removed.
  - The fight ends only when the engine reports the encounter `ended` (its `winner_side`). PCs all at 0 HP keep rolling death saves on their turns until then.
  - A wipe or a `max_rounds` timeout ends the session with `endings.on_defeat`; a full retreat uses `endings.on_retreat`. An encounter's `on_victory`, when set, ends the session with that resolution.
  - `retreat` in combat is refused in v1.
- **Events and hooks:** one monotonic `event_id` counter covers exploration, combat (wrapped as `mode: "combat"`) and DM hook emits.
  - Exploration event types: `session_started`, `moved`, `talked`, `object_result`, `scouted`, `choice_made`, `retreated`, `waited`, `mode_changed`, `dm_hook`.
  - Hooks carry ids only. Story, secret and resolution text stay in the module.
  - `object_used` at party scope carries `contracts.player_object_result` (no DC, object HP or linked effects). A DM-scope copy adds `result_dm`. A linked object's change reaches a player only through that viewer's own VisibilityDelta.
  - `emit_dm_hook` accepts only `contracts.hook_fact_keys(hook)` with typed values. `arc_stage_changed` needs the module `arc_id`, module stage ids (`from_stage` may be absent or null) and a slug `reason` (`[a-z0-9_-]`, at most 64). Payloads carrying module secret, story or hook text are refused. Only these exact values skip that text check: a `from_stage` or `to_stage` that is a declared stage id, and a `reason` equal to the same hook's declared `to_stage`. Any other `reason` is still allowed unless it matches DM text. A refusal says "The DM hook was refused." with the reason in `dm_error`.
  - The engine never emits `choice_prompt`. The DM layer sends it with `emit_dm_hook`; it must name a module choice with exactly its prompt and options (`choice_prompt_emit(module, choice_id)` builds one), with scope `party` and no `viewer_ids`, because `open_choice` is shown to every seat. Any other scope is refused. That opens the choice and fires `fallback: {trigger: "choice"}` secrets.
  - Secret fallbacks reveal a not-yet-revealed secret to the party with `source: "scene"`: `enter_room` when a party member is in that room, `choice` when its prompt is accepted. They never fire twice.
- **AI seats:** in `srd2024.dm.ai_players`. Only `policy: "heuristic"` runs; `"llm"` is refused.
  - Exploration choices read only the seat's PlayerView. Combat uses the arena heuristic driver.
  - `run_ai_turns(state, rules, max_steps)` steps until a human seat is up or the session ends.
- **Replay:** the trace stores the module sha256, the seed, the party, and every accepted intent and DM emit. The digest is the sha256 of the final state, without `log`. The golden trace is `examples/sessions/dm/lamplighters-vault.golden.dm-trace.json`, which sits outside the arena replay index.

## AI DM: Web table (#224)

`bin/srd-web --dm-module fixture` (or a module JSON path; `--seed`, `--rules`, `--port` apply) serves the AI DM lobby and fog-of-war table on 127.0.0.1 and prints a `#token=` URL. Same security model as the tabletop (loopback only, bearer token, Host/Origin/Sec-Fetch-Site checks, JSON-only bodies of at most 4 KB, strict field allowlists, static allowlist); no gateway mode. Code: `srd2024.dm.web` (`DMGame`, `DMServer`, `ExplorationEngine` over `dm.exploration`), client `web/dm/` (not on the Pages allowlist).
- `GET /api/dm/lobby`: module id and title, `settings.min_party`/`max_party`, prefabs (id, name), `started`, human seats.
- `POST /api/dm/start {seats: [{seat_id, prefab_id, seat: human|ai}]}`: once; prefab characters only (custom characters deferred); at least one human seat; seat ids are lowercase slugs that don't clash with cast ids. AI seats run right away.
- `GET /api/dm/view?viewer=<human seat>`: `{view: PlayerView, controls: {your_turn, mode, round?, movement_remaining_ft?, weapons?: [{slug, name, targets}]}, viewers}`. AI seats and `table` are refused (403). A weapon's `targets` are the enemies in that seat's own view that it can be used on from here. The client offers only those.
- `POST /api/dm/intent {viewer, intent}`: `intent.actor_id` (and `object.actor_id`) must be `viewer` (403 otherwise). Exploration: `move {to}`, `interact {object: {object_id, action, tool?}}`, `wait`, `talk`, `scout`, `choose`, `retreat`. Combat: `move`, `attack {target_id, weapon?}`, `end_turn`, `dodge`, `dash`, `disengage`. Steps the engine, runs AI seats until a human is up, and returns only this viewer's `deltas` (list, event order), party/viewer `hooks` (never `dm`), reduced `events` (unseen actors and targets blanked; no enemy HP or AC), `party`, `mode`, `active_actor_id`, `controls`. An engine refusal is 422 `{ok: false, error, rejection?}`; error text naming any module cast, object, item or secret id/name becomes "The engine refused that intent." An attack refused for reach, range or line of sight says so (a fixed line, no names or distances), but only when that is the engine's actual reason and the target is in that actor's view. Any other target gets the same generic line as one that doesn't exist., and a rejection for an object the viewer has never seen always reads `unknown_object` (no existence oracle).
- `GET /api/dm/table`: `{table: TableView}`. There is no DM view over HTTP. `dm_error` (DM-scope engine detail) and DM-scope hooks (`result_dm`) are never forwarded.
- DM STUB (`srd2024.dm.dm_stub`, `DMGame(..., dm_stub=True)`; the DM swarm's layer replaces it at I2): after each step, in exploration with no choice open, the first unanswered module choice whose room holds a conscious party member is opened through `exploration.emit_dm_hook(choice_prompt_emit(...))`, addressed to the human seats. The client shows `open_choice` (prompt and option labels, the one allowed module text) as buttons that send `choose`.
- Client: intent and decision replies also carry `room_id` (the viewer's own `PlayerView.room_id`, null once it has left). The Viewer panel shows that room and `told_event_id`, which view, intent and decision replies carry: the newest event that seat was told about. It counts only the seat's own hooks, its own map deltas, and events in its own replies whose actor it sees. It never comes from `event_id` or `map.event_id`, which also move for other seats' actions and DM-scope hooks, so don't show those to a player. The party view has no event number. An accepted reply clears the last refusal or typo message. Drag your token (preview over known tiles only) or type `move 15 30` / `move to 15,30`; click a visible object for its action card; results show "Mechanics" from the party hook's `PlayerObjectResult` (roll totals, skill, success, damage, `broke`; never a DC, object HP or linked effects) plus a template line and the raw JSON. Enemy tokens show their `hp_band` only. DM swarm seam: mount into `<section id="dm-chronicle" data-owner="dm-swarm">` and listen for `document` CustomEvent `dm:event` with `detail {viewer, event_id, mode, events, hooks, narration}` (the party view sends viewer `table` with nothing in it).

### AI DM: template narrator and Chronicle (#238)

`srd2024.dm.narration` writes the DM Voice lines from templates: no LLM, no broker, no clock and no RNG. `DMGame(..., narrator="offline")` is the default; `"off"` turns it off (CLI: `bin/srd-web --dm-module fixture --narrator off`). `"llm"` is the model narrator (#253, below). Anything else, including `broker`, is refused in DM mode.
- **Payload:** `GET /api/dm/view` carries that seat's whole Chronicle so far, and `POST /api/dm/intent` only its new lines, both as `narration: [{speaker, beat, line}]`. `line` is the frozen `NarrationLine` (`source: "offline"`, `audience: "viewer"`). `speaker` is `{kind: "narrator"}` or `{kind: "npc", id, name}` for an NPC the viewer sees now. No template quotes an NPC yet. `beat` is the hook type. `/api/dm/table` carries no narration.
- **Timing:** lines are written after the engine commits and kept per human seat outside the game state, so a reconnect returns the same lines with the same `request_id`s (the opening plus the last 200). A line's `event_id` is never newer than the reply it arrives in. If narration raises, the reply still succeeds with no new lines. State, digest and trace are identical with the narrator off, offline or raising.
- **Attacks (`combat_outcome`, #249):** each `attack_roll` or `spell_attack_roll` gets one line, such as "Bram hits Goblin Lamp-Thief." It's built from a single `events_for_viewer` record, using only `type`, `actor_id`, `target_id`, `hit` and `crit`. It never gives damage, HP, AC, a roll total or a health state. A creature the seat can't see isn't named, and if neither side can be named there is no line. `combat_outcome` is narration-only: it isn't in `HOOK_TYPES` and can't be emitted.
- **Inputs:** only the seat's `PlayerView` and its filtered hooks and events, never the module, session state or `dm_view`. Names come from that view's party, tokens and objects; anything else is generic ("Someone"), and ids never print. A room name needs a known tile of that room. Choice prompts and option labels are the only authored prose. A `secret_revealed` line never says what the secret is and needs its id in `known_secrets`; `object_used` lines never mention secrets. `party_status` speaks only when a member's up/down/dead state changes or a fight stops.
- **Client:** `web/dm/dm-chronicle.js` shows each seat's lines with speaker and source tags (`template` for `offline`) and drops duplicates and lines ahead of their event. The epilogue panel uses the `resolution` hook's outcome, the public option label, and its narration line. An object result told in the Chronicle isn't told again in the result card.

### AI DM: model narrator (#253)

`bin/srd-web --dm-module fixture --director --narrator llm` uses Gemini 4 Neon for narration. The default is still `offline`. Code: `srd2024.dm.llm_narrator` (driver, spend cap, breaker, worker pool, `LiveChronicle`) and `srd2024.dm.scene` (payloads, parsers and guards; no I/O).
- **Key:** only from `GEMINI_API_KEY` in the environment. `bin/srd-with-gemini-key COMMAND...` sets it from the environment, the keyring (service `agent-srd-2024`, key `gemini-api-key`) or a private 0600 file, and never puts it on a command line. AI DM mode refuses every key option, `--api-base` and `--api-key-env`. A missing key exits 2. Never print the key or pass it as an argument.
- **Options (only with `--narrator llm`):** `--narrator-model gemini:gemini-4-neon` (the only model allowed, and only on Google's own endpoint), `--narrator-timeout-s` (default 20, at most 60), `--narrator-budget-usd` (default 1.00, at most 20) and `--scene-context dm|public` (default `dm`).
- **Turns never wait:** template lines go out first. Jobs are copied under the game lock and queued after it's released: at most 3 calls at once, 1 per seat, and 2 waiting jobs per seat. An extra job is dropped. A good reply replaces its line once (`source: "llm"`, `rev` 1). Results that arrive after the run ends are dropped, except each seat's epilogue (below). So the last commit's other lines always keep their templates. `view` has `narration_rev` (null unless `llm`), and the client polls `view` every 2 s only while it's a number (`web/dm/dm-poll.js`).
- **Rewrites (per-action lines):** one call per human seat per commit. It's sent only the template lines, facts with names instead of ids or numbers, the names and choice text that seat was shown, and up to 6 earlier lines. `combat_outcome` and `party_status` lines always keep their template, because no check can reliably catch an invented wound or death.
- **Scenes:** the opening, and each seat's own first entry to a room (never a scout or another seat's entry), once per room. The writer gets what that seat can see now. With `dm`, it also gets the current room's `story` and, for the opening only, the module `hook`. A separate judge call then checks the text against the secrets, hidden names, choices, resolutions, room story and what the seat can see. Only exactly `{"reveals": false}` passes. `public` sends no DM text and makes no judge call.
- **Epilogue (#257):** when the engine sends a `resolution` hook, each human seat's resolution line can be replaced once, even though the run is over. Nothing else from that commit is sent, and that seat's waiting jobs are dropped. The writer gets the outcome, the chosen option's label (if that seat was shown it), the party members in view and that seat's last 6 lines. With `dm`, it also gets the text of the secrets that seat knows and of the resolution that happened. Both may be put in other words but never copied. Its own judge treats every other secret and resolution as forbidden. With `public`, no module text is sent and there is no judge. An ending with no `resolution` hook (a give-up, or a director ending such as `stalled`) keeps its usual text.
- **Guards:** text is refused if it contains a DM string, shares 20 or more characters with DM text (unless all of that is inside one name or label that seat can see; a rewrite may also keep its own template's words), or has a new number, an unseen name or any id, the key, or too much text (300 characters for a rewrite, 600 for a scene or epilogue). Rewrites and epilogues are also checked for invented outcomes, such as a death the template doesn't state. Anything refused keeps its template. DM text is compared in two forms: as words, and as letters and digits only. Accents, combining marks and invisible characters are removed first, Cyrillic and Greek look-alikes become ASCII, and the second form also treats I/l/1/| and 0/o as the same. So nothing put between letters hides a copy. Hidden names are found in the second form too, so a harmless phrase that happens to spell one is refused ("wrens" contains "Wren"). Any other character that isn't plain English text is refused (`guard_script`), unless that seat's own names or labels, or the template, use it.
- **Spend and breaker:** each call reserves its worst-case cost first, so concurrent calls can't pass the cap. Missing usage costs the whole reservation. A quota, auth, endpoint or redirect error, the spend cap, or 3 failures in a row switches the session to templates for good. stderr gets reason codes, counts, latency and tokens only.
- **Live check:** `bin/srd-with-gemini-key bin/srd-dm-narrator-smoke --probe` tests the thinking settings, which are **unverified** until it's run. Without `--probe`, it plays the fixture and prints sources, scene lines, latency, fallbacks, tokens and cost. Both make paid calls. If the API rejects the settings, templates stay and nothing is changed automatically.

## AI DM: Director (#237)

`srd2024.dm.director` is the deterministic DM loop driver that replaces the DM stub. Turn it on with `bin/srd-web --dm-module fixture --director` or `DMGame(..., dm_stub=False)`; the default is still the stub. `--director` without `--dm-module` is an error (exit 2), and the launch message on stderr says which DM layer is running. Its state is a JSON-safe dict outside the engine state and the digest. Library use: `dm = new_director(state)`, then `settle(dm, state, ExplorationEngine(rules))` returns `(dm, state, results, info)`, stopping at a human turn, an open decision or a run outcome (an all-AI party always reaches an outcome).

- **Arc:** emits `arc_stage_changed` for the declared stages among `complication` (a room beyond the start room, or an encounter), `choice` (a choice opened) and `resolved` (a story resolution, not a retreat or defeat). Forward only, once each; a stage whose fact never happened is skipped. `reason` is the target stage id.
- **Choices:** one opens while a conscious member stays in its room, after 1 round if every secret it would force out is already revealed, else after 6. After 12 rounds without progress (30 with a human up) the first unanswered choice opens anywhere. Human seats answer; if none is up, AI seats do.
- **Status:** characters are `up`, `dying`, `stable`, `dead` or `escaped`; the party is `healthy`, `in_danger`, `near_wipe` (half or more down, or everyone up at 25% HP or less) or `wiped`.
- **Crisis:** an ally's death or becoming near-wipe opens one decision, at the end of the combat round or at once outside combat. Until it is answered, `POST /api/dm/intent` returns 409.
- **`POST /api/dm/decision {viewer, decision_id, option}`** (all three required; 404 with the stub on): `option` is `continue`, `retreat` or `give_up`. Human seats whose characters are up vote (all human seats if none is up); AI seats defer. The majority decides and a tie means retreat. Any human seat may send `give_up` at any time (`decision_id: null` when none is open). Errors: 400 malformed or unavailable, 403 not your seat or vote, 409 stale, already answered or run over. A success has the same body as an intent.
- **Retreat:** AI seats leave with normal `move` and `retreat` intents; a human gets its next step as `director.retreat.next_intent` and submits it. The engine can't retreat in combat, so the order waits until the fight is won. Nobody carries a fallen ally.
- **Responses:** with the director on, view, intent and decision replies add `director {arc_stage, party_status, characters, decision, retreat, outcome}`. `outcome` is null or `{outcome: resolved|retreated|gave_up|wiped, cause, resolution_id, arc_stage, secrets_revealed, fallen, left_behind}`; `secrets_revealed` lists only ids that viewer knows. Giving up ends the run in the DM layer only: the engine state and digest don't change, `view.mode` doesn't become `ended`, and later intents return 409 "The run is over."

### AI DM free-text intents (#239)

`srd2024.dm.intent_mapper` turns a player's text into a proposed intent. It's deterministic: no LLM, dice or state. It reads only that viewer's `PlayerView` and the text, and the engine still decides.
- **API:** `map_choice(view, text)`, `map_object(view, text)`, `map_text(view, text)` (both; text that fits both is unclear) and `map_crisis(text, allowed)` (`continue`, `retreat`, `give_up`; a pure function with no route yet). None of them raises. Text over 200 characters (`SAY_TEXT_MAX`) is unclear.
- **Results:** `{status: "matched", kind: "choice"|"object", intent}`, `{status: "matched", kind: "crisis", option}`, or `{status: "unclear", message}`. The message is fixed, whatever the cause, and never repeats the text.
- **Grammar:** every word must be explained, with the verb first (a choice also keeps its label's word order). Negations, questions, conditions, quotes, unknown words, and two actions or targets are all unclear. A choice needs its option's verb plus more than half of the label (a pronoun from the prompt counts as one word), or the whole label. A label that contains a negation can only be picked with its button.
- **Objects:** only objects whose tile is `visible` in `map.visibility`. A remembered, hidden or missing object gets the same reply. The action must be in the `ObjectView`, and a tool is never proposed. Choices and objects map only in exploration.
- **`POST /api/dm/say {viewer, text}`** (human seats only, usual token and Origin checks) returns `{ok, event_id, proposal}`. Over-long or non-string text gets a 400. With the director on, an open decision or a run outcome gets the same 409 as `intent`, and the client drops its proposal. It never steps the engine or emits a hook. To act, send `proposal.intent` to `/api/dm/intent`. The proposal may be stale by then, and the engine's check is the one that counts.
- **Client (`web/dm/dm-say.js`):** shows the proposal with Confirm and Cancel, and sends nothing without Confirm. It drops the proposal when the viewer, mode, open choice or `event_id` changes. The `move 15 30` box still works.

## Attribution (CC-BY-4.0)

When quoting or summarizing rules from this pack, include this notice:

This work includes material from the System Reference Document 5.2 (“SRD 5.2”) by Wizards of the Coast LLC, available at https://www.dndbeyond.com/srd. The SRD 5.2 is licensed under the Creative Commons Attribution 4.0 International License, available at https://creativecommons.org/licenses/by/4.0/legalcode.
