# AI DM / Narrator Specification (Issue #179 — Track A)

> **Status:** Locked contract for Stage 2 (`dm-core`, `dm-web-cli`) and Stage 3 (`dm-verifier`).
> **Worktree:** `/home/pshouse/Work/tries/m8-ai-dm-narrator` (branch `feat/ai-dm-narrator`).
> **Scope:** Pluggable AI Dungeon Master / Narrator layer across CLI interactive play (`bin/srd-arena play`, `bin/srd-arena dungeon-play`) and the local Browser Tabletop (`bin/srd-web`), plus a dedicated **DM Chronicle** UI panel.

---

## 1. Neuro-Symbolic Non-Negotiables

Every implementation and verification gate MUST uphold all five invariants:

1. **Python 3.11+ Stdlib Only**
   - Zero third-party Python or JS dependencies.
   - Strictly Python 3.11-compatible syntax: **no PEP 701 nested quotes inside f-string expressions** (e.g., never write `f"{d['k']}"` inside double-quoted f-strings where quotes match; use distinct quotes or extract a local variable).
2. **Zero Mechanical Authority & Zero Digest Impact**
   - Narration is a pure read-only sidecar over already-adjudicated engine outputs (`events`, `narrative_hooks`, `state`, `rest_record`, `result`).
   - Narration MUST NEVER mutate `EncounterState`, `DeterministicRNG`, `recharge_rng`, `legal_actions`, `cooldowns`, `party_carryover`, `actions[i]["intent"]`, `actions[i]["events"]`, `actions[i]["state_diff"]`, `rests`, `scorecard`, `MatchTranscript["digest"]`, or `DungeonTranscript["digest"]`.
   - Replaying any narrated single-encounter match (`replay_match`) or multi-room dungeon (`replay_dungeon`) MUST yield `deterministic_match == True` with byte-identical digests to the same seed played without narration.
   - Do NOT add narration keys to `initial_state`, `final_state`, `actions[i]["events"]`, `rests`, `scorecard`, or digest payloads. Live narration streams to CLI `output_fn`, `narrator_callback`, and `/api/state`.
3. **Secret-Scrubbed Everywhere**
   - Every narrated line MUST pass through `scrub_secrets()` (from `srd2024.arena.agents`) before reaching CLI `output_fn`, `narrator_callback`, `/api/state`, or any optional trace metadata.
   - `LLMNarrator` MUST pass its explicit API key and resolved environment key value into `scrub_secrets(text, secret_values)`.
4. **Strict Partial Observability & Security (`#21` + ADR 0001 CSP)**
   - **Partial observability:** Narration MUST NEVER receive or emit hidden opposing exact `hp`, `hp_max`, `temp_hp`, `ac`, `effective_ac`, save `dc` (when hidden), remaining spell slots, or private death-save rolls/tallies. Opposing health is described strictly via public `hp_band` (`unharmed`, `scratched`, `bloodied`, `critical`, `defeated`).
   - **Launch-locked configuration (`#21`):** The browser NEVER configures API keys, `api_base`, `api_key_env`, remote URLs, or `--narrator` / `--dm-style`. All narrator settings are fixed at process launch on CLI / `bin/srd-web`. No new `POST` endpoints or client-controllable URLs.
   - **Strict CSP (ADR 0001) & Static Hygiene:**
     - Browser rendering uses `textContent` / `el()` / `badge()` exclusively.
     - **Zero** `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval(`, `new Function`.
     - **Zero** inline styles (`.style`, `setAttribute("style", ...)`).
     - **Zero** `localStorage`, `sessionStorage`, `document.cookie`, or external `http(s)://` URLs.
     - **Zero standalone word `Inter` (case-sensitive `\bInter\b`) anywhere under `web/`** (including comments, CSS, and tests — e.g., write "between-room", NEVER "Inter-room") because `web/tests/page.test.js` enforces system-fonts-only with `/\bInter\b/`.
     - Keep all `web/tabletop/*` files OFF `scripts/site_files.py`.
5. **Never Stall Combat**
   - `LLMNarrator` uses a bounded single-shot HTTP timeout (`timeout_s=8.0` default, ignoring provider-level `MIN_TIMEOUT_S` floors like 180s), bounded output length, zero multi-attempt retry backoffs, and automatic transparent fallback to `OfflineNarrator(style=self.style)` on ANY error, timeout, missing credential, or blank response.
   - In `web_server.py`, narration NEVER holds `self._cv` while generating text, NEVER deadlocks `/api/state` or `submit()`, and runs `LLMNarrator` asynchronously on a dedicated FIFO daemon worker thread with epoch fencing.

---

## 2. Core Narrator API Contract (`src/srd2024/arena/narrator.py` — owned by `dm-core`)

### 2.1 Public Constants & Entry Schema

```python
DM_STYLES: tuple[str, ...] = ("classic", "terse", "cinematic")
NARRATION_KINDS: tuple[str, ...] = ("scene", "action", "rest", "finish")
NARRATION_SOURCES: tuple[str, ...] = ("llm", "offline")

DEFAULT_NARRATOR_TIMEOUT_S: float = 8.0
DEFAULT_NARRATOR_MAX_TOKENS: int = 220
DEFAULT_NARRATOR_TEMPERATURE: float = 0.7
MAX_NARRATION_CHARS: int = 600
```

Canonical narration entry dict schema (used by `make_narration_entry`, `narrator_callback`, and `/api/state`):

```python
{
    "seq": int,            # 1-based strictly increasing sequence number
    "kind": str,           # "scene" | "action" | "rest" | "finish"
    "round": int | None,   # combat round number (int >= 1) or None (e.g. rest)
    "room_index": int | None,  # 0-based dungeon room index or None (single encounter)
    "text": str,           # secret-scrubbed, leak-scrubbed, plain text prose
    "source": str,         # "llm" | "offline" (actual producer of this line)
}
```

### 2.2 `Narrator` Protocol

```python
class Narrator(Protocol):
    style: str        # one of DM_STYLES
    source: str       # configured primary source: "offline" | "llm"
    last_source: str  # actual source of the most recent narrate_* call: "offline" | "llm"

    def narrate_scene(self, context: dict[str, Any]) -> str: ...
    def narrate_action(self, action_record: dict[str, Any], context: dict[str, Any]) -> str | None: ...
    def narrate_short_rest(self, rest_record: dict[str, Any], context: dict[str, Any]) -> str: ...
    def narrate_finish(self, result: dict[str, Any], context: dict[str, Any]) -> str: ...
```

### 2.3 Context & Input Contracts (Partial-Observability Safe)

Callers pass partial-observability-clean dicts, AND `narrator.py` defensively sanitizes all inputs before reading them:

1. **`narrate_scene(context: dict[str, Any]) -> str`**
   - `context` keys (all optional except `scenario_name` / `room_name` fallback):
     - `scenario_id: str`, `scenario_name: str`, `description: str`
     - `dungeon_name: str | None`, `room_name: str | None`, `room_index: int | None`, `total_rooms: int | None`
     - `round: int` (typically `1`)
     - `viewer_side: str` (`"party"` default | `"enemy"`)
     - `bounds: dict[str, int] | None` (`min_x`, `min_y`, `max_x`, `max_y`)
     - `terrain: dict[str, Any] | None` (`walls`, `difficult_terrain`, `cover`)
     - `party: list[dict[str, Any]]` (public lineup: `id`, `name`, `size`, `position`, `alive`, `hp_band`, `conditions`; when `viewer_side == "party"`, may include ally `hp`/`hp_max` or class label, NEVER enemy hidden stats)
     - `enemies: list[dict[str, Any]]` (strictly public fields ONLY: `id`, `name`, `source_id`, `size`, `position`, `alive`, `hp_band`, `conditions`, `visible_effects` — **NEVER `hp`, `hp_max`, `temp_hp`, `ac`, `effective_ac`, `spellcasting`, `slots`**)
     - `initiative_order: list[str]` (display names in initiative order)
   - Returns a non-empty opening/room-entry narration grounded in room/scenario name, terrain/cover/walls summary, and party vs. enemy lineup without leaking hidden enemy HP/AC.

2. **`narrate_action(action_record: dict[str, Any], context: dict[str, Any]) -> str | None`**
   - `action_record` keys (subset of `MatchTranscript["actions"][i]`):
     - `seq: int`, `round: int`, `actor_id: str`, `actor_name: str`, `side: str`
     - `intent: dict[str, Any]`
     - `events: list[dict[str, Any]]`
     - `narrative_hooks: list[str]`
     - `table_talk: str | None`
     - `auto_skipped: bool`, `auto_end_turn: bool`, `forced_fallback: bool`
   - `context` keys:
     - `scenario_name: str`, `room_name: str | None`, `room_index: int | None`, `round: int`, `viewer_side: str` (`"party"` | `"enemy"`)
     - `combatant_names: dict[str, str]` (`id -> display name`)
     - `combatant_sides: dict[str, str]` (`id -> "party" | "enemy"`)
     - `terrain: dict[str, Any] | None`
   - **Skip policy (`None` return):**
     - Returns `None` for empty/boilerplate turns:
       - `events` and `narrative_hooks` both empty, OR
       - `intent.type == "end_turn"` AND `events` contain ONLY routine lifecycle events (`turn_ended`, `turn_started`, `effect_expired`) with no `death_save`, `damage_applied`, `healing_applied`, `condition_applied`, `condition_ended`, `regeneration`, `death_burst`, or `encounter_ended`.
       - In `"terse"` style, pure `move` actions whose `events` contain ONLY `moved` (no `opportunity_attack`, `stood_up`, `teleported`, `damage_applied`, `combatant_defeated`, `pc_unconscious`) also return `None`.
     - All combat beats (attacks, crits, misses, masteries, cleave/graze/nick/push/sap/slow/topple/vex, opportunity attacks, Shield/Parry reactions, spells, saves, healing, buffs, concentration start/break, class features, Dodge/Dash/Disengage/Help/Shield don/doff, Heroic Inspiration rerolls, death saves, unconsciousness, kills, death bursts) return a non-empty `str`.

3. **`narrate_short_rest(rest_record: dict[str, Any], context: dict[str, Any]) -> str`**
   - `rest_record` keys (from `resolve_short_rest` / `rests` entry):
     - `taken: bool`, `after_room_index: int`, `after_room_id: str`
     - `per_pc: dict[str, dict[str, Any]]` (`hp_before`, `hp_after`, `hit_dice_spent`, `hit_dice_remaining`, `resources_recovered`, `slots_recovered`)
   - `context` keys:
     - `dungeon_name: str`, `room_name: str`, `next_room_name: str | None`, `room_index: int`, `total_rooms: int`, `pc_names: dict[str, str]`, `viewer_side: str`
   - Returns a non-empty campfire/recovery beat (or brisk push-on beat when `taken is False`).

4. **`narrate_finish(result: dict[str, Any], context: dict[str, Any]) -> str`**
   - `result` keys:
     - `winner: str` (`"party"` | `"enemy"` | `"draw"`)
     - `rounds: int`
     - Optional dungeon fields: `rooms_cleared: int`, `total_rooms: int`, `kind: str` (`"dungeon_trace"` or single match)
     - Optional party survival summary: `party_alive: int`, `party_total: int`, `fallen_names: list[str]`, `survivor_names: list[str]`
   - `context` keys:
     - `scenario_name: str`, `dungeon_name: str | None`, `room_index: int | None`, `total_rooms: int | None`, `viewer_side: str`
   - Returns a non-empty victory / defeat / draw epilogue.

### 2.4 Exported Sanitization & Entry Helpers

- **`sanitize_narration_text(text: str, *, secrets: list[str] | None = None) -> str`**
  1. Redacts secrets via `scrub_secrets(str(text), secrets)`.
  2. Strips hidden mechanical leaks using `runner._observer_event_text()` (strips `vs AC N`, `AC N`, `DC N`, `N/M HP`, `N temp HP`, `level-N spell slots`, and death-save rolls/tallies).
  3. Replaces control characters (`\r`, `\n`, `\t`, `\x00-\x1f`, `\x7f-\x9f`) with spaces, collapses repeated spaces, and trims cleanly to `MAX_NARRATION_CHARS` (word-boundary truncation with `"…"` if exceeded).
- **`sanitize_narration_context(context: dict[str, Any]) -> dict[str, Any]`**
  - Deep-copies `context` and strips hidden fields (`hp`, `hp_max`, `temp_hp`, `ac`, `effective_ac`, `spellcasting`, `slots`, `slots_max`, `feat_spellcasting`, `death_saves`, `class_resources`, `ability_mods`) from every combatant on the hidden side (`enemies` when `viewer_side != "enemy"`; `party` when `viewer_side == "enemy"`).
- **`sanitize_action_for_narration(action_record: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]`**
  - Returns a sanitized copy of `action_record` with:
    - `narrative_hooks` passed through `sanitize_narration_text`.
    - `events` stripped of any hidden-side exact HP/AC/DC/slot fields (`target_ac`, `ac`, `hp`, `hp_max`, `hp_before`, `hp_after`, `remaining_hp`, `temp_hp`, `slots`, `dc` when opposing-sourced, and `death_save` roll/tally fields).
    - `table_talk` scrubbed via `scrub_secrets` (and omitted if spoken by the opposing hidden side!).
- **`make_narration_entry(seq: int, kind: str, text: str, *, source: str, round: int | None = None, room_index: int | None = None) -> dict[str, Any]`**
  - Validates `kind in NARRATION_KINDS`, `source in NARRATION_SOURCES`, `seq >= 1`.
  - Runs `sanitize_narration_text(text)` and returns the canonical entry dict.

### 2.5 `OfflineNarrator`

```python
class OfflineNarrator:
    def __init__(self, style: str = "classic") -> None: ...
```

- Validates `style in DM_STYLES` (raises `ValueError` otherwise).
- Sets `self.style = style`, `self.source = "offline"`, `self.last_source = "offline"`, `self.name = f"offline:{style}"`.
- **Strictly deterministic & zero-network:** NEVER imports or mutates Python's global `random` module or engine RNG. Any template phrasing variation uses a pure deterministic index derived from `(seq, round, actor_name, event_count)`.
- **Rich event coverage:** Grounds prose in actual structured `events` and sanitized `narrative_hooks`:
  - Scene: room/scenario title, terrain features (walls/corridors, difficult terrain rubble/mire, half & three-quarters cover pillars), party lineup, and enemy threat summary (names & counts, never enemy HP/AC).
  - Attacks: weapon/monster action name, hit vs. miss, **critical hit**, damage total & damage type, resistance/immunity/vulnerability callouts, **weapon masteries** (`cleave`, `graze`, `nick`, `push`, `sap`, `slow`, `topple`, `vex`), Opportunity Attacks, reactive `Shield` / `Parry`.
  - Spells: spell name, damage/save outcomes, AoE sweeps, healing, buffs/conditions, `concentration_started` / `concentration_ended`, `spell_blocked` / `legendary_resistance_used`.
  - Class features & tactics: `second_wind`, `action_surge`, `lay_on_hands`, `preserve_life`, `action_dodge`, `action_dash`, `action_disengage`, `action_help`, `shield_doffed` / `shield_donned`, `heroic_inspiration_spent`, `stood_up`, `teleported`, `moved` (classic/cinematic only).
  - High-drama outcomes: `pc_unconscious`, `death_save` (without leaking roll/tally), `pc_stabilized`, `combatant_defeated` / `combatant_died`, `death_burst`, `regeneration`.
  - Short rest: HP recovered per resting PC, Hit Dice spent, Arcane Recovery / class resource restoration, or pushing straight ahead when skipped.
  - Finish: distinct victory, defeat, and draw epilogues (plus rooms cleared summary for dungeons).
- **Distinct style presets:**
  - `"classic"`: evocative, balanced tabletop DM prose (1–2 sentences).
  - `"terse"`: crisp, tactical punchy callouts (1 short sentence; skips plain moves).
  - `"cinematic"`: vivid, atmospheric storytelling with heightened drama on crits, kills, spells, and room entries (2–3 sentences).

### 2.6 `LLMNarrator`

```python
class LLMNarrator:
    def __init__(
        self,
        driver_spec: str | dict[str, Any],
        *,
        style: str = "classic",
        api_base: str | None = None,
        api_key_env: str | None = None,
        api_key: str | None = None,
        temperature: float = DEFAULT_NARRATOR_TEMPERATURE,
        max_tokens: int = DEFAULT_NARRATOR_MAX_TOKENS,
        timeout_s: float = DEFAULT_NARRATOR_TIMEOUT_S,
        http_transport: HttpTransport | None = None,
        fallback: Narrator | None = None,
    ) -> None: ...
```

- **Validation:**
  - `style in DM_STYLES`, `timeout_s > 0`, `max_tokens >= 16` — else `ValueError`.
  - Instantiates the underlying live driver via `create_driver(driver_spec, api_base=api_base, api_key_env=api_key_env, api_key=api_key, temperature=temperature, max_tokens=max_tokens, timeout_s=timeout_s, http_transport=http_transport)`.
  - MUST verify `isinstance(driver, BaseLLMDriver)` (supporting `anthropic:`, `openai:`, `xai:`, `gemini:`, `openai-compat:`, `typesafe:`, `claude-code:`). Rejects offline combat drivers (`random`, `greedy`, `heuristic-tactical`, `human`, `replay`) with a clear `ValueError`.
- **Single-shot bounded transport (NEVER stalls combat):**
  - Does NOT call `driver.decide()` or `driver._send()` (which run 4-attempt 2s/8s/30s backoffs and expect tactical JSON intents).
  - Calls `url, headers, payload = driver._build_request(system_prompt, user_prompt)` -> `_assert_safe_llm_url(url)` -> `resp = driver._transport(url, headers, payload, self.timeout_s)` -> `raw_text, _usage = driver._parse_response(resp)`.
  - Notice `self.timeout_s` (default `8.0`) is passed directly to `_transport(...)`, so `XAIDriver`/`GeminiDriver`'s 180s combat `MIN_TIMEOUT_S` NEVER stalls narration!
  - **Special handling for `typesafe:<model>` (`JevDriver`):**
    `JevDriver` targets TypeSafe AI's Choice API (`POST /v1/systemone`) rather than free-form chat completions. For `JevDriver`, `LLMNarrator` generates up to 3 distinct offline candidate beats (one from each style or variant), builds a `/v1/systemone` Choice payload over those candidates, validates `_assert_safe_llm_url(url)`, sends via `driver._transport(url, headers, payload, self.timeout_s)`, selects the highest-probability candidate (setting `self.last_source = "llm"`), and falls back cleanly on any error/timeout.
- **Prompting & continuity:**
  - Maintains a small in-memory rolling buffer (`_recent_beats: list[str]`, max 4 entries) passed in the user prompt as `"recent_narration"` for narrative continuity (never touches engine state).
  - System prompt explicitly enforces:
    1. Neuro-symbolic rule: narrate ONLY the adjudicated facts in the JSON payload; never invent hits, misses, damage numbers, rolls, or conditions.
    2. Partial observability: never reveal or guess enemy exact HP, max HP, AC, save DCs, or spell slots; use qualitative condition bands only.
    3. Style preset voice (`classic` / `terse` / `cinematic`), plain prose only (no JSON, no Markdown headings/code fences, no `[DM]` prefix), 1–3 sentences max.
- **Fail-safe fallback:**
  - Wraps every LLM call in `try ... except Exception:`.
  - If the call raises (timeout, HTTP error, `ProviderUnavailable`, `RetryableLLMError`, malformed JSON, missing key) OR returns empty/whitespace text after sanitization:
    - Sets `self.last_source = "offline"`.
    - Delegates to `self._fallback` (default `OfflineNarrator(style=self.style)`) and returns its sanitized result.
  - On success:
    - Sets `self.last_source = "llm"`.
    - Strips any accidental leading `[DM]` / quotes / Markdown fences, runs `sanitize_narration_text(text, secrets=secret_values)`, appends to `_recent_beats[-4:]`, and returns it.
  - Note: for `narrate_action`, runs the skip-policy check FIRST (before calling any LLM!) so boilerplate `end_turn` / terse plain moves NEVER waste an API call!

### 2.7 Factory: `create_narrator`

```python
def create_narrator(
    spec: str | dict[str, Any] | None,
    *,
    style: str = "classic",
    api_base: str | None = None,
    api_key_env: str | None = None,
    api_key: str | None = None,
    temperature: float = DEFAULT_NARRATOR_TEMPERATURE,
    max_tokens: int = DEFAULT_NARRATOR_MAX_TOKENS,
    timeout_s: float = DEFAULT_NARRATOR_TIMEOUT_S,
    http_transport: HttpTransport | None = None,
) -> Narrator | None: ...
```

Behavior table:
- Invalid `style` (not in `DM_STYLES`) -> raises `ValueError` (even if `spec is None`).
- `spec is None` -> returns `None`.
- `spec == "offline"` (case-insensitive, stripped) or dict with `driver`/`spec`/`type` == `"offline"` -> returns `OfflineNarrator(style=style)`.
- Valid live LLM provider spec (`anthropic:`, `openai:`, `xai:`, `gemini:`, `openai-compat:`, `typesafe:`, `claude-code:`, or dict form) -> returns `LLMNarrator(...)`.
- Empty string `""`, offline combat driver (`"random"`, `"greedy"`, `"heuristic-tactical"`, `"human"`, `"replay"`), or unknown spec -> raises `ValueError`.

### 2.8 Exports in `src/srd2024/arena/__init__.py`

`dm-core` adds these exports to `src/srd2024/arena/__init__.py` and `__all__`:
- `DM_STYLES`, `NARRATION_KINDS`, `NARRATION_SOURCES`
- `Narrator`, `OfflineNarrator`, `LLMNarrator`
- `create_narrator`, `make_narration_entry`, `sanitize_narration_text`

---

## 3. CLI, Session, Dungeon & Web Integration Contract (owned by `dm-web-cli`)

### 3.1 CLI Flags

Add identical optional flags to:
1. `bin/srd-arena play` (and `bin/srd arena play`) in `src/srd2024/runtime/arena_bridge.py`
2. `bin/srd-arena dungeon-play` (and `bin/srd arena dungeon-play`) in `src/srd2024/runtime/arena_bridge.py`
3. `bin/srd-web` in `src/srd2024/arena/web_server.py`

Flags:
- `--narrator <spec>` (`dest="narrator"`, `default=None`):
  `"Optional AI DM / Narrator spec: 'offline' or a live LLM spec (anthropic:<model>, openai:<model>, xai:<model>, gemini:<model>, openai-compat:<model>, typesafe:<model>)."`
- `--dm-style <style>` (`dest="dm_style"`, `choices=list(DM_STYLES)`, `default="classic"`):
  `"Narrator prose style preset: classic (default), terse, or cinematic."`

Validation:
- `execute_arena_play(..., narrator_spec: str | dict[str, Any] | None = None, dm_style: str = "classic")` and `execute_arena_dungeon_play(..., narrator_spec: str | dict[str, Any] | None = None, dm_style: str = "classic")` build `narrator = create_narrator(narrator_spec, style=dm_style, api_base=api_base, api_key_env=api_key_env)` and pass it through.
- Invalid `--narrator` or `--dm-style` raises `ValueError` -> exit code `2` on CLI and `bin/srd-web`.
- When `--format json` is used on `play` / `dungeon-play`, `[DM]` narration goes to `output_fn` (which is already bound to `sys.stderr`), keeping `stdout` strictly pure JSON.

### 3.2 `src/srd2024/arena/session.py` (`run_interactive_session`)

Add optional keyword-only parameters (defaulting to current behavior):

```python
narrator: Any = None,
narrator_callback: Callable[[dict[str, Any]], None] | None = None,
room_index: int | None = None,
emit_finish: bool = True,
```

Emission points (ALL guarded by `if narrator is not None:`, NEVER mutating `state`, RNG, `actions`, `scorecard`, or `digest`):
1. **Viewer side resolution:**
   `viewer_side = "enemy" if human_sides == {"enemy"} else "party"`
2. **Scene narration (after encounter start / banner, when `not resumed`):**
   - Build partial-observability `scene_ctx` from `compiled`, `state`, `viewer_side`, `room_index` (opposing side has ONLY public fields: `id`, `name`, `source_id`, `size`, `position`, `alive`, `hp_band`, `conditions`, `visible_effects`).
   - Call `text = narrator.narrate_scene(scene_ctx)`.
   - If non-empty string, scrub and emit via `narrator_callback(entry)` if set, else `output_fn(f"[DM] {entry['text']}")`.
3. **Action narration (after each accepted action, auto-skip with events, mid-turn drop, forced fallback, or auto end_turn):**
   - Build `action_ctx` (`scenario_name`, `room_name`, `room_index`, `round`, `viewer_side`, `combatant_names`, `combatant_sides`, `terrain`).
   - Call `text = narrator.narrate_action(action_record, action_ctx)`.
   - If `isinstance(text, str) and text.strip()`, scrub and emit via `narrator_callback(entry)` if set, else `output_fn(f"[DM] {entry['text']}")`.
4. **Finish narration (at match end, when `emit_finish is True`):**
   - Build `finish_result` (`winner`, `rounds`, `party_alive`, `party_total`, `survivor_names`, `fallen_names`) and `finish_ctx`.
   - Call `text = narrator.narrate_finish(finish_result, finish_ctx)`.
   - If non-empty string, scrub and emit via `narrator_callback(entry)` if set, else `output_fn(f"[DM] {entry['text']}")`.
5. **Zero-crash guard:** Wrap `narrator.narrate_*` calls in `session.py` with `try ... except Exception:` so even a custom third-party narrator stub can never abort an encounter or corrupt a transcript.

### 3.3 `src/srd2024/arena/dungeon.py` (`run_interactive_dungeon`)

Add optional keyword-only parameters:

```python
narrator: Any = None,
narrator_callback: Callable[[dict[str, Any]], None] | None = None,
```

Behavior:
1. For each room `room_idx`, pass `narrator=narrator`, `narrator_callback=narrator_callback`, `room_index=room_idx`, `emit_finish=False` into `run_interactive_session(...)`.
2. After each inter-room Short Rest (whether `taken` is `True` or `False`, when `narrator is not None`):
   - Call `narrator.narrate_short_rest(rest_entry, rest_ctx)` and emit via `narrator_callback(entry)` or `output_fn(f"[DM] {entry['text']}")`.
3. At dungeon completion (after `trace["digest"]` is computed, when `narrator is not None`):
   - Call `narrator.narrate_finish(finish_result, finish_ctx)` with `kind="dungeon_trace"`, `rooms_cleared`, `total_rooms`, `winner`, `rounds`, and emit via `narrator_callback(entry)` or `output_fn(f"[DM] {entry['text']}")`.
4. `dungeon_trace` (`schema_version: "5"`) digest and `replay_dungeon()` parity MUST remain 100% unchanged!

### 3.4 `src/srd2024/arena/web_server.py` (Keep Edits Cleanly Additive!)

> **Merge-safety note:** Keep all changes in `web_server.py` strictly additive (small localized blocks) so parallel PRs touching seat drivers merge cleanly.

1. **Static allowlist:**
   ```python
   STATIC_FILES["/narrator-view.js"] = "tabletop/narrator-view.js"
   ```
2. **Constants:**
   ```python
   MAX_NARRATION_ENTRIES = 2000
   MAX_NARRATION_PER_RESPONSE = 200
   MAX_NARRATION_QUEUE = 64
   ```
3. **`TabletopConfig` additive fields:**
   ```python
   narrator_spec: str | None = None
   dm_style: str = "classic"
   ```
4. **`build_narrator(config: TabletopConfig) -> Any`:**
   Calls `create_narrator(config.narrator_spec, style=config.dm_style, api_base=config.api_base, api_key_env=config.api_key_env)`.
5. **`TabletopSession` non-blocking narration lifecycle:**
   - `__init__(self, config, *, rules, nl_driver=None, narrator=None)`:
     - Validates `config.dm_style in DM_STYLES`.
     - Resolves `self.narrator = narrator if narrator is not None else build_narrator(config)`.
     - Initializes `self._narration: list[dict[str, Any]] = []`, `self._narration_seq: int = 0`, `self._narration_epoch: int = 0`, `self._narration_pending: int = 0`.
     - If `isinstance(self.narrator, LLMNarrator)`: starts a single FIFO daemon thread `self._narrator_thread` reading from `self._narrator_queue: queue.Queue` (`maxsize=MAX_NARRATION_QUEUE`).
   - **Offline vs. LLM execution:**
     - `OfflineNarrator` (or any non-`LLMNarrator` fast/stub narrator): executes synchronously *outside* `self._cv`, then calls `self._record_narration(entry)` which acquires `self._cv` only to increment `self._narration_seq` and append to `self._narration`. Zero race conditions in tests, zero lock contention!
     - `LLMNarrator`: wrapped in a thin `_AsyncWebNarrator` proxy passed into `run_interactive_session` (and used for dungeon rest/finish). Its `narrate_*` methods enqueue `(epoch, kind, round_num, room_index, method_name, args_copy)` via non-blocking `put_nowait` (if full, drop oldest item to never stall) and return `None` immediately. The background `_narrator_thread` invokes `self.narrator.narrate_*` completely off `self._cv`, checks `epoch == self._narration_epoch`, records the entry via `self._record_narration(...)`, and decrements `self._narration_pending`.
   - **Epoch fencing & cleanup:**
     - On `restart()`, `launch_custom()`, and `edit_builder()`: increment `self._narration_epoch += 1`, drain any queued items from `self._narrator_queue`, reset `self._narration_pending = 0` (for drained items), and capture `narration_mark = self._narration_seq` before starting the new session thread.
     - On `shutdown()`: increment `self._narration_epoch += 1`, enqueue `None` sentinel, join `self._narrator_thread` with `timeout=2.0`.
   - **`_run_dungeon()`:**
     - Passes `narrator=self._session_narrator()`, `narrator_callback=self._record_narration`, `room_index=r_idx`, `emit_finish=False` into `run_interactive_session`.
     - Emits `"rest"` narration after each inter-room Short Rest and `"finish"` narration when the dungeon completes.
6. **`GET /api/state` & `snapshot()` additive contract:**
   - Query param `narration_since` (optional non-negative int, default `0`; invalid non-digit returns `400`).
   - `snapshot(self, *, since: int = 0, narration_since: int = 0)`:
     - Adds `"narrator": self.narrator is not None` inside `"features"`.
     - Adds top-level fields:
       - `"dm_style": self.config.dm_style if self.narrator is not None else None`
       - `"narration": entries` (list of entries with `seq > narration_since`, max `MAX_NARRATION_PER_RESPONSE`)
       - `"narration_next": entries[-1]["seq"] if entries else narration_since`
       - `"narration_pending": bool(self._narration_pending > 0)`
   - All `POST` handlers returning `snapshot(...)` pass `narration_since=narration_mark` captured prior to the action so new narration entries arrive in the same response without duplicates.

### 3.5 Browser UI: DM Chronicle (`web/tabletop/*`)

1. **`web/tabletop/tabletop-model.js`:**
   - Export `DM_STYLES`, `NARRATION_KINDS`, `NARRATION_SOURCES`, `validateNarrationEntry`, `newNarrationEntries`.
   - Update `validateState(raw)` fail-closed (all new fields optional when omitted for full backward compatibility with existing tests, strictly validated when present):
     - `features.narrator`: optional `boolean`.
     - `dm_style`: optional `null` or string in `DM_STYLES`.
     - `narration`: optional array (max 500 items) where every entry satisfies `validateNarrationEntry(entry)` (`isInt(seq) && seq >= 1`, `NARRATION_KINDS.has(kind)`, `round === null || isInt(round)`, `room_index === null || isInt(room_index)`, `isStr(text)`, `NARRATION_SOURCES.has(source)`).
     - `narration_next`: optional `isInt(v) && v >= 0`.
     - `narration_pending`: optional `boolean`.
2. **`web/tabletop/narrator-view.js` (new ES module):**
   - Imports ONLY `badge, el` from `../lib/board-view.js`.
   - Exports:
     - `kindLabel(kind)` -> `"Scene"` | `"Action"` | `"Short Rest"` | `"Epilogue"`
     - `styleLabel(style)` -> `"Classic"` | `"Terse"` | `"Cinematic"`
     - `formatNarrationMeta(entry)` -> compact label (e.g. `"Room 1 · Round 2"` / `"Round 1"` / `"Short Rest"` / `"Epilogue"`).
     - `createChroniclePanel({ onToggle })` -> builds `<section class="panel pad tt-chronicle" aria-label="DM Chronicle" aria-live="polite">` with header, style pill, pending status pill, Collapse/Expand button, and `<ol class="tt-chronicle-list">`.
     - `renderChroniclePanel(panel, { enabled, dmStyle, entries, pending, collapsed })` -> pure DOM update via `textContent` / `el()` only; hides panel (`panel.root.hidden = !enabled`) when narrator is off.
3. **`web/tabletop/tabletop.js`:**
   - Tracks `lastNarrationSeq = 0`, `narrationHistory = []`, `chronicleCollapsed = false`.
   - Mounts `chroniclePanel` in `right` **AFTER `roster`** (preserving the exact regex guard in `web/tests/tabletop.test.js` line 642: `el("h2", { class: "sec-h", text: "Status" }), me, recentBox, roster,`!).
   - Polls `GET /api/state?since=${lastSeq}&narration_since=${lastNarrationSeq}` whenever `state.status === "running" || state.narration_pending === true`.
   - Deduplicates incoming entries via `newNarrationEntries(state.narration || [], lastNarrationSeq)` (capping `narrationHistory` at 500).
   - Resets `narrationHistory = []` on `playAgain`, `onLaunched`, and `editBuilder` (keeping `lastNarrationSeq` monotonic).
4. **`web/tabletop/tabletop.css`:**
   - Adds clean, theme-token-based classes `.tt-chronicle*` (`.tt-chronicle`, `.tt-chronicle-head`, `.tt-chronicle-list`, `.tt-chron-entry`, `.tt-chron-entry.k-scene`, `.k-action`, `.k-rest`, `.k-finish`, `.tt-chron-meta`, `.tt-chron-text`, `.tt-chron-pending`). No inline styles, no `@font-face`, no forbidden font names.
5. **`web/tests/tabletop.test.js`:**
   - Update ONLY line 336 expected `web/tabletop/` JS file list to `["builder-model.js", "builder-view.js", "narrator-view.js", "tabletop-model.js", "tabletop.js"]`.
6. **`skills/srd-2024/SKILL.md`:**
   - Document `--narrator <spec>`, `--dm-style classic|terse|cinematic`, offline vs. live LLM narration, neuro-symbolic zero-digest-impact boundary, and the **DM Chronicle** panel in `bin/srd-web` (both in the Stage 4 prose and Quick Reference table).

---

## 4. Strict File Ownership Split (Zero Overlap)

| Agent | Stage | Owned Files (Exclusive Write Set) |
|---|---|---|
| `dm-core` | 2A | `src/srd2024/arena/narrator.py` (new), `src/srd2024/arena/__init__.py` (exports only), `tests/test_narrator.py` (new) |
| `dm-web-cli` | 2B | `src/srd2024/arena/session.py`, `src/srd2024/arena/dungeon.py`, `src/srd2024/arena/web_server.py`, `src/srd2024/runtime/arena_bridge.py`, `web/tabletop/narrator-view.js` (new), `web/tabletop/tabletop-model.js`, `web/tabletop/tabletop.js`, `web/tabletop/tabletop.css`, `web/tests/tabletop.test.js` (line 336 list only), `web/tests/narrator.test.js` (new), `tests/test_web_narrator.py` (new), `skills/srd-2024/SKILL.md` |
| `dm-verifier` | 3 | Read-only audit + full test & security gate execution |

**Rules:**
- Neither `dm-core` nor `dm-web-cli` may edit files owned by the other.
- NEVER touch `/home/pshouse/Work/agent-srd-2024`.

---

## 5. Required Test Coverage & Stage 3 Verification Gates

### 5.1 `tests/test_narrator.py` (`dm-core`)
- `create_narrator(None)` -> `None`; `create_narrator("offline", style=...)` -> `OfflineNarrator` for all 3 `DM_STYLES`; invalid style or unknown/combat driver spec (`"random"`, `"heuristic-tactical"`, `""`) raises `ValueError`.
- `OfflineNarrator` across all 3 styles (`classic`, `terse`, `cinematic`): deterministic output (identical calls produce identical text, global `random` untouched), `narrate_scene`, `narrate_action` (hit, miss, crit, mastery, spell, heal, class feature, kill, death save, plain `end_turn` -> `None`, terse plain `move` -> `None`), `narrate_short_rest` (taken & skipped), `narrate_finish` (party win, enemy win, draw, dungeon clear).
- `LLMNarrator` with injected fake `http_transport` across ALL provider prefixes (`anthropic:`, `openai:`, `xai:`, `gemini:`, `openai-compat:`, `typesafe:`): verifies single-shot request shape, bounded `timeout_s`, `last_source == "llm"`, rolling beat continuity, and secret scrubbing.
- `LLMNarrator` graceful fallback on `TimeoutError`, HTTP 500/429, `URLError`, missing API key, and blank response -> returns valid offline prose with `last_source == "offline"` and NEVER raises.
- Partial-observability red-team test: passing raw enemy `hp`, `hp_max`, `ac`, `slots`, `vs AC 15`, `(12/22 HP)`, `Death Save (14): 2/3 successes` into `narrate_scene` / `narrate_action` NEVER leaks exact enemy HP, AC, DC, slots, or death-save rolls/tallies into either LLM prompts or output strings.
- Secret scrubbing red-team test: `sk-...`, `Bearer ...`, `AIza...`, `ghp_...`, and explicit API key values in hooks or mock LLM output are always replaced with `[REDACTED]`.

### 5.2 `tests/test_web_narrator.py` (`dm-web-cli`)
- **CLI integration:** `bin/srd-arena play --narrator offline --dm-style classic|terse|cinematic` and `dungeon-play --narrator offline` emit `[DM]` narration lines, keep `--format json` stdout pure JSON, reject bad `--narrator` / `--dm-style` with exit code 2.
- **Digest & replay parity:** Running `run_interactive_session` (single encounter) and `run_interactive_dungeon` (multi-room dungeon) WITH `OfflineNarrator` produces **bit-for-bit identical `digest`** to running WITHOUT a narrator, and `replay_match()` / `replay_dungeon()` return `deterministic_match: True`.
- **Web server integration:**
  - `GET /narrator-view.js` returns `200` with CSP + `nosniff` headers.
  - `TabletopServer` with `--narrator offline --dm-style cinematic`: `/api/state` exposes `features.narrator == True`, `dm_style == "cinematic"`, incremental `narration` entries with `narration_since` / `narration_next`, `narration_pending == False`, valid `narration_since=-1` -> `400`.
  - `TabletopServer` without `--narrator`: `features.narrator == False`, `dm_style is None`, `narration == []`.
  - Non-blocking `LLMNarrator` test: slow/failing mock transport (e.g. sleeping 0.3s or timing out) NEVER deadlocks `/api/state` or `submit()`, falls back cleanly to `source == "offline"`, and drops stale epoch entries on `/api/restart`.
  - Security: browser cannot pass `narrator` or `api_base` via `/api/start` or `/api/action` (rejected `400`); narrated enemy lines never leak enemy exact HP/AC; secrets in narration are scrubbed.

### 5.3 `web/tests/narrator.test.js` (`dm-web-cli`)
- `validateState` accepts valid `narration`, `narration_next`, `narration_pending`, `dm_style`, `features.narrator` and fails closed on malformed entries (bad `kind`, bad `source`, non-int `seq`, bad `dm_style`, non-bool `features.narrator`).
- `newNarrationEntries` deduplicates and sorts by `seq`.
- `kindLabel`, `styleLabel`, `formatNarrationMeta` unit tests.
- Static CSP & hygiene audit on `web/tabletop/narrator-view.js` (no `innerHTML`, no `.style`, no external URLs, no `localStorage`, no standalone `\bInter\b` word, stays off `scripts/site_files.py`).

### 5.4 Stage 3 Full Verification Gates (`dm-verifier`)
1. `python3 scripts/run_tests.py` (all Python unit/integration tests pass)
2. `node --test web/tests/*.test.js` (all Node/JS tests including `page.test.js`, `tabletop.test.js`, `narrator.test.js` pass)
3. `bash scripts/check_site.sh` (Pages allowlist & hygiene passes)
4. Python 3.11 AST syntax check across all modified/added `.py` files (verifying zero PEP 701 nested f-string quotes and zero third-party imports)
5. Independent audit of partial observability, secret scrubbing, digest parity (`deterministic_match: True`), non-blocking web concurrency, and `git diff` cleanliness.
