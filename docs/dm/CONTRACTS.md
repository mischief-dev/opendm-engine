# AI DM contracts (I1)

Status: **I1 frozen**, then tightened (`CONTRACTS_VERSION` 2). The source of truth is `src/srd2024/dm/contracts.py` (types) and `src/srd2024/dm/module.py` (module format v1). After the freeze, changes go through CTO only. Additive fields bump `CONTRACTS_VERSION`.

The engine swarm owns both files. The DM swarm codes against them: before I1 against stub events built from these types, after I1 against real engine output.

## 1. Who owns what

| Concern | Owner | Notes |
|---|---|---|
| Rules, dice, movement, objects, visibility | Engine (`engine/`, `dm/exploration.py`, `dm/objects.py`, `dm/visibility.py`) | Deterministic. Every roll goes through `DeterministicRNG`. |
| Arc state, story choices, retreat logic, narration | DM layer (new `dm/` modules owned by the DM swarm, plus the narrator) | Never resolves an action, rolls dice, changes object state or computes visibility. |
| Module data | Engine (`dm/module.py`) | The DM layer reads story fields from it. |

## 2. The flow of one step

```
intent ──► engine.step_exploration ──► EngineEvent(s) ──► Hook(s) ──► DM layer ──► NarrationRequest ──► narrator ──► NarrationLine
                         │                                   ▲
                         └──► VisibilityService ──► VisibilityDelta per viewer ──► that viewer's client
```

1. Every committed engine event has an `event_id` that is monotonic per session, across exploration and combat.
2. Hooks, deltas, narration requests and narration lines carry the `event_id` that caused them. A client never applies a narration line or delta for an event it hasn't received.
3. Narration never changes state. With the narrator off, on template, or on Gemini, the game state and digests are byte-identical.
4. `EngineEvent.type` is the closed set `EngineEventType` (a `str` enum). It covers every type `engine/combat.py` emits and the exploration events (`session_started`, `mode_changed`, `moved`, `talked`, `object_result`, `scouted`, `choice_made`, `retreated`, `waited`, `dm_hook`). `moved` is both. A refusal is an `ObjectRejection`, not an event, so there is no `object_rejected` type. Traces store the type as a plain string, the enum's value, and `validate_engine_event` rejects any other string without rewriting the event.

## 3. Hook vocabulary (frozen)

| Hook | Emitted by | Payload type | Scope |
|---|---|---|---|
| `scene_enter` | engine | `SceneEnterPayload` | party |
| `encounter_start` | engine | `EncounterStartPayload` | party |
| `secret_revealed` | engine | `SecretRevealedPayload` (id only) | party, or the listed viewers |
| `object_used` | engine | `ObjectUsedPayload`: party scope carries `PlayerObjectResult` (no DC, object HP or linked effects); a DM-scope copy adds `result_dm` (the full `ObjectResult`) | party, plus a dm copy |
| `arc_stage_changed` | DM layer via `DMHookEmit` | `ArcStageChangedPayload` | party or dm |
| `choice_prompt` | **DM layer only**, via `DMHookEmit`. It must name a module choice. The engine then opens the choice (`PlayerView.open_choice`) and accepts `choose`, and never emits `choice_prompt` itself. | `ChoicePromptPayload` | party |
| `resolution` | engine | `ResolutionPayload` | party |
| `retreat` | engine | `RetreatPayload` | party |
| `party_status` | engine | `PartyStatusPayload` | party |

Hook payloads carry **ids, never story text or secret text**. There is one exception: a choice's `prompt` and option `label`s are player-facing module text, written to be shown, so they may appear in `choice_prompt` payloads and in `PlayerView.open_choice`.

Each hook's payload has a stable set of fact keys, `contracts.hook_fact_keys(hook)`: its TypedDict's required keys plus any of its optional keys. Narration templates may rely on exactly those keys. The DM layer looks text up in the module, which is DM scope, and puts into a `NarrationRequest.facts` only what the audience may know.

`DMHookEmit` is the only way the DM layer writes into the event stream. The engine validates the hook, assigns the next `event_id`, records it in the trace, and changes no game state.

## 4. Exploration intents

`move`, `talk`, `interact` (wraps `ObjectIntent`), `scout`, `choose`, `retreat`, `wait`. These are non-initiative: one intent per party member per exploration turn, round-robin over the conscious party.

`screen_exploration_intent` is the pre-resolution gate. It never draws from the RNG and never writes the state it is given.

- `interact`: when `actor_id` and `object.actor_id` are both present and differ, the gate returns the existing `bad_action` rejection (`"You can't do that with it."`) and stops. No die is rolled, and the session state and the RNG index stay as they were. Omitting `object.actor_id` is not this rejection.
- `scout`: `toward` is an id. `toward_kind` (`exit` or `room`) is optional, so a builder or a committed trace that sends only `toward` still replays. When it is absent, a kind is inferred if the id is exactly an exit or exactly a room. `bad_action` (`"You can't look that way."`) is only for an ambiguous id (both an exit and a room, and no kind) and for a present kind that does not match. An unknown id with no kind is not this rejection. The sentence does not reveal which kind the id is. When `toward_kind` is present, an id that is both matches the kind that was named.

While `mode == "combat"`, the existing combat intent vocabulary (`engine/combat.py` `step()`) applies unchanged. The engine starts combat when a module encounter triggers (`encounter_start`), and goes back to exploration when the encounter ends.

## 5. Objects

- `ObjectIntent {actor_id, object_id, action, tool?}` comes in.
- The engine validates it: the object exists and isn't hidden; the actor can see it; the actor is in reach (5 ft); the action exists; the state allows it; the actor has the tool, uses left, and an action left.
- The result is either an `ObjectRejection` with a `reason` code, or an `ObjectResult` with the rolls, the before and after states, damage and object HP, linked effects, secrets revealed (first time only), items transferred, noise, and whether sight or movement changed.

v1 resolves `door` (open, close, pick, force, bash with HP), `lever` (check with linked effects) and `container` (contents plus a one-time secret). Traps and improvised actions are deferred.

## 6. Fog of war

- Per-viewer tile states are `hidden`, `remembered` and `visible`, and they are monotonic. v1 uses line of sight only: walls, plus objects whose state blocks sight, computed exactly as engine `has_line_of_sight`.
- Shared map memory is a per-module setting, on by default.
- Payloads:
  - `VisibilityDelta` goes to one viewer after each event. Its `tiles_changed` refreshes known tiles whose flags changed, such as a door that opened.
  - `MapSnapshot` is sent on join or reconnect.
  - `PlayerView` is everything one player's client may receive.
  - `TableView` is the party union.
  - `DMView` is DM and admin only, and is never serialized to a player.
- Tokens: enemy and neutral tokens carry `hp_band` (unhurt, hurt, bloodied, down) and never numbers. Only party tokens are `PartyTokenView`, with `hp` and `hp_max`.
- Delta ordering: tile lists are row-major (y, then x), and token and object lists are sorted by id. A viewer whose view didn't change gets no delta.
- Leak rule: no player payload contains a hidden tile, a token on a tile that viewer can't see, a hidden object, an unrevealed secret id, or any story or secret text. Leak tests run on the serialized payloads.

## 7. Narration (provisional until CTO fixes it at I1)

`NarratorMode` is `off`, `offline` (the template narrator) or `broker` (an LLM through the gateway's model broker). These match the shipping `--narrator` modes.

`NarrationRequest {request_id, event_id, hook, audience, viewer_ids, facts, style?, max_chars}` goes to the narrator, which sends back `NarrationLine {request_id, event_id, text, source, audience, viewer_ids}`. For a module's declared public text (section 8), `hook` is `scene_enter` and `facts` is exactly `{public_text: str}`. `public_text` is a `NarrationRequest` fact only: it is not in `SceneEnterPayload`, and a hook can't supply it. Every narrator mode that narrates says it word for word, as its own line. The intro goes to every human seat at the start, before the opening line. A room's description goes to a viewer the first time that viewer enters the room, never on another seat's entry or a scout. The `scene_enter` hook is sent once per room, so a later seat's own entry is read from its `PlayerView.room_id`, and the line has the view's `event_id`. `source` is a `NarratorMode`. The template narrator (`offline`) is the default, and Gemini runs only through the existing gateway routing (`broker`).

## 8. Module format v1

The schema is `srd2024.dm.module/1`. One JSON document has these top-level keys:

- `id`, `title`, `license`, `description`
- `public_intro` and `rooms[].public_description`: optional player-facing text. Declaring one makes it public. Each is one line of plain text, at most 600 characters. A module fails to load if either contains a whole DM string of any length, or shares a run of 20 or more characters with DM text, ignoring case and spacing. The only run allowed is one wholly inside a public name or choice text (edge spaces and punctuation aside). The check can't catch a secret told in other words, so authors must. Describe only things that don't change. Both are display only: `module.engine_module` leaves out exactly these two keys, and `module_sha256` and the session's module copy use its result. Editing this text therefore never breaks a replay, and a trace doesn't record it. All other fields are hashed, DM text included.
- `settings`: `shared_memory`, `sight_range_ft`, `max_party`, `min_party`
- `map`: `bounds`, `walls`, `difficult_terrain`, `cover`. Engine feet, on a 5-ft grid.
- `rooms[]`: `id`, `name`, `area` (inclusive `[x1, y1, x2, y2]` rectangles), `story` (DM), and `exits[]` (`id`, `label`, `pos`, `to_room`, `leaves_module`).
- `objects[]`: `id`, `name`, `kind`, `room`, `pos`, `hidden`, `states[]` (`id`, `blocks_move`, `blocks_sight`), `start_state`, `hp`, `ac`, `damage_threshold`, `contents`, `story` (DM, per state), and `actions[]`. Each action has:
  - `id`, `from_states`
  - `resolve`: `auto`, `check` or `damage`
  - `check {skill, ability, dc}`, `damage {dice, ability}`, `on_break`
  - `tool`, `reuse`, `cost`
  - `on_success` / `on_failure`: `{set_state, links[], reveal_secrets[], give_items[], noise}`
- `items[]`: `id`, `name`, `story` (DM).
- `secrets[]`: `id`, `text` (DM), `critical`, and `fallback`.
  - `fallback` is `{trigger: "enter_room", room}` or `{trigger: "choice", choice}`. When the trigger fires, the engine reveals the secret to the party if nothing else has.
  - A **critical** secret needs at least two reveal paths: runnable object actions that list it in `reveal_secrets`, or cast members' `talk_reveals`. It also needs a fallback.
- `cast[]`: `id`, `name`, `monster` (SRD slug), `side`, `room`, `pos`, `story` (DM), `talk_reveals[]`.
- `encounters[]`: `id`, `room`, `trigger {type: enter_room|object|talk|manual, ...}`, `cast_ids[]`, `max_rounds`, `on_victory`.
- `hook` (DM), `arc {id, start_stage, stages[]}`, `choices[]` (`id`, `room`, `prompt`, `options[] {id, label, resolution}`), `resolutions[]` (`id`, `outcome`, `text`). These are **provisional** until the DM swarm's fields land through CTO.
- `endings`: `{on_retreat, on_defeat}`, each naming a resolution with that outcome. The engine ends the session with `on_retreat` when the whole party leaves through an exit, and with `on_defeat` on a party wipe or a combat round timeout. Every resolution must be referenced by a choice option, an encounter's `on_victory`, or `endings`.
- `prefabs[]`: `id`, `name`, `spec` (a `compile_character` spec), `items[]`.
- `start`: `room`, `positions[]` (one per seat).

`validate_module` checks:
- the shape, and every cross-reference;
- object state reachability, as a fixed point across objects that follows links only from actions that can actually run;
- critical-secret reveal paths, and that every resolution is wired to something;
- that room rectangles are inside the bounds (checked before any cells are enumerated) and that positions are in bounds and off walls. It never raises on malformed input.

The fixture module `src/srd2024/dm/fixtures/lamplighters-vault.module.json` ("The Lamplighter's Vault") is original. It has a gatehouse, a goblin guardroom, a lever alcove, and a barred vault holding a chest and a prisoner, plus one choice and a retreat exit. It is the I2 module.

## 9. Deferred in v1

Light, darkness and darkvision; partial-cover detail levels (`TokenView.detail == "marker"` is reserved); hidden-creature detection; traps, mechanisms and special objects; improvised object actions; perf tuning beyond the basic check of under 100 ms per move.
