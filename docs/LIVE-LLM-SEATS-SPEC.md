# Live LLM Seats in `bin/srd-web` — Design Spec

> Neuro-symbolic split: the deterministic Python engine remains the sole mechanical authority (dice, RNG, modifiers, AC/HP/DC, bounds/LoS/cover, conditions, legal actions, and replay digests). Live LLM seats add real tactical agency, character voice, table talk, and cross-room dungeon memory *on top of* that authority.

---

## 1. `#21` Security Model (Zero Browser Credentials / Zero Arbitrary URLs)

1. The browser **never** sends API keys, env var names, raw URLs, or arbitrary driver strings.
2. Live LLM endpoints are **opt-in at server launch** via `bin/srd-web` CLI flags:
   - `--llm-profile <spec>` (repeatable): registers one named server-side profile.
     - Format: `<id>=<driver_spec>[;base=<url>][;key_env=<ENV>][;temp=<float>][;label=<text>]`
     - Example (local RTX 3060 Ollama/vLLM):
       `--llm-profile rtx3060=openai-compat:qwen2.5:7b;base=http://127.0.0.1:11434/v1;label=Local RTX 3060 (Qwen 2.5 7B)`
     - Example (cloud Anthropic):
       `--llm-profile claude=anthropic:claude-sonnet-4-6;label=Claude Sonnet 4.6`
     - Profile IDs are normalized to opaque safe IDs `llm:<slug>` (`^[a-z0-9][a-z0-9_-]{0,31}$`).
     - Any custom `base=` URL is validated immediately at launch with `_assert_safe_llm_url` (HTTPS or loopback HTTP only, no userinfo, no secret query parameters).
   - `--allow-local-llm` (opt-in flag): enables local loopback OpenAI-compatible model registration:
     - `--local-llm-base` (default `http://127.0.0.1:11434/v1`, **loopback-only enforced**).
     - `--local-llm-model <model>` (or env `SRD_LOCAL_LLM_MODEL`): registers `llm:local` (`openai-compat:<model>`).
     - If `--allow-local-llm` is passed without `--local-llm-model`, probes `<local-llm-base>/models` once at startup (2 s timeout, stdlib `urllib`, loopback-only) and registers discovered models as `llm:local-<slug>` (failing non-fatally if no local server is running).
3. `GET /api/builder/catalog` exposes only **safe public metadata** in `character_options.llm_profiles`:
   ```json
   {
     "id": "llm:rtx3060",
     "label": "Local RTX 3060 (Qwen 2.5 7B)",
     "provider": "openai-compat",
     "model": "qwen2.5:7b",
     "locality": "local"
   }
   ```
   No `api_key`, `api_key_env`, or raw URL ever appears in `/api/builder/catalog`, `/api/state`, traces, or logs.
4. `compile_launch_payload()` and `import_builder_json()` fail closed (HTTP 422) on any unregistered `llm:...` profile or raw provider spec. When no LLM profiles are configured, `ALLOWED_BROWSER_DRIVERS` (`heuristic-tactical`, `greedy`, `random`) stays unchanged.

---

## 2. Per-Seat Driver & Persona Bindings

- `POST /api/builder/launch` keeps all existing fields and adds optional per-PC fields on `party[idx]`:
  - `agent`: `"inherit"` / `null` (use `party_agent`), an offline driver, or a registered `llm:<slug>` profile ID.
  - `persona`: optional preset ID from `PERSONA_PRESETS` (`""`, `"stoic-vanguard"`, `"cautious-tactician"`, `"brash-brawler"`, `"sarcastic-skirmisher"`, `"devout-healer"`, `"arcane-scholar"`).
  - `persona_note`: optional custom voice/flavor note (max 160 chars, control-character stripped).
- Top-level `party_agent` and `enemy_agent` also accept any registered `llm:<slug>` profile ID in addition to offline drivers.
- All per-PC bindings survive `Edit & Rerun` (`normalize_builder_payload` -> `builderStateFromDraft`) and `Play again`.

---

## 3. Personas, Table Talk & Cross-Room Memory (`src/srd2024/arena/llm_seats.py`)

- `LLMSeatDriver` wraps any `BaseLLMDriver` (or `JevDriver`) and implements the `AgentDriver` protocol (`.name`, `.decide(observation)`, `.reset(seed)`):
  - **Persona prompt injection:** appends concise, bounded character-voice instructions via `BaseLLMDriver.extra_system_prompt` (default `None`, zero change to existing benchmarks), encouraging brief in-character `table_talk` while obeying strict legal-action JSON rules.
  - **Cross-room `SeatMemory`:** bounded ring buffer (max 8 entries, <= 140 chars each) persisting across multi-room dungeon rooms and Short Rests:
    - Records room clears, notable party hooks (sanitized via `_sanitize_hook_for_hud`), and Short Rest recovery summaries.
    - Enforces strict partial observability: party-side memory never stores enemy exact HP/AC/slots or enemy table talk.
    - Persistent `LLMSeatDriver` instances are created once before the dungeon room loop in `TabletopSession._run_dungeon()` and filtered to active room combatants for `run_interactive_session()` (avoiding dead-PC `seat_overrides` errors).
  - **Graceful Fallback:** if an LLM endpoint fails (`ProviderUnavailable`, `RetryableLLMError`, timeout, malformed JSON), `LLMSeatDriver` falls back for that decision to `HeuristicTacticalDriver`, emits a secret-scrubbed fallback notice + log line, and keeps the session moving without breaking replay determinism.

---

## 4. Tabletop Thinking & Fallback Status

- Additive optional field on `/api/state`:
  ```json
  "seat_activity": {
    "thinking": {
      "actor_id": "pc-talia",
      "actor_name": "Talia Spark",
      "profile_id": "llm:rtx3060",
      "label": "Local RTX 3060 (Qwen 2.5 7B)"
    },
    "fallbacks": [
      {
        "actor_id": "pc-talia",
        "actor_name": "Talia Spark",
        "profile_id": "llm:rtx3060",
        "label": "Local RTX 3060 (Qwen 2.5 7B)",
        "reason": "connection refused",
        "count": 1
      }
    ]
  }
  ```
- `statusText(state)` in `web/tabletop/tabletop-model.js` renders `"<actor_name> (<label>) is thinking…"` while `status === "running"` and `thinking` is non-null.
- `web/tabletop/tabletop.js` surfaces fallback notices cleanly via `textContent` (strict ADR 0001 CSP, zero inline styles).

---

## 5. File Ownership & Zero-Collision Boundaries

- Owned by `agy-omarchy`:
  - `docs/LIVE-LLM-SEATS-SPEC.md`
  - `src/srd2024/arena/llm_seats.py`
  - `src/srd2024/arena/builder.py`
  - `web/tabletop/builder-model.js`, `web/tabletop/builder-view.js`
  - `tests/test_web_llm_seats.py`, `web/tests/builder.test.js`
- Minimal additive hooks:
  - `src/srd2024/arena/agents.py` (`BaseLLMDriver.extra_system_prompt = None`)
  - `src/srd2024/arena/web_server.py` (CLI flags `--llm-profile` / `--allow-local-llm` / `--local-llm-base` / `--local-llm-model`, catalog profiles, persistent dungeon seat drivers, `seat_activity` in `snapshot()`)
  - `web/tabletop/tabletop-model.js`, `web/tabletop/tabletop.js`, `web/tabletop/tabletop.css` (`seat_activity` validation, thinking status text, fallback indicator, builder drawer LLM styles)
  - `skills/srd-2024/SKILL.md` (CLI flags & profile summary)
