# OpenDM Rules Engine

The rules engine for OpenDM: a zero-server, local-first knowledge pack and rules engine **built on the SRD 5.2**, compiled for AI agents, CLIs, and static web frontends. Built from the upstream CC-BY-4.0 English dataset [`5e-bits/5e-srd-api`](https://github.com/5e-bits/5e-srd-api) (`packages/5e-database/src/2024/en`, 25 files, 2,029 entities), replacing Web 2.0 server infrastructure (MongoDB, Express, GraphQL, Docker) with deterministic offline artifacts and pure Python 3.11+ standard-library tooling.

## Key Capabilities

- **Zero dependencies & zero-install execution**: Runs strictly on Python 3.11+ stdlib (`sqlite3` + FTS5/BM25, `json`, `argparse`) with executable wrappers in `bin/` (`bin/srd-build`, `bin/srd`, `bin/srd-mcp`).
- **Single portable SQLite database (`dist/srd2024.sqlite`)**: Normalized entities across all 25 SRD 5.2 resource types, inverted facet index (`entity_facets`), contentless FTS5 search (`entities_fts`) with typographic punctuation normalization (`Dragon's` <-> `Dragon’s`), directed cross-reference graph (`edges` with preserved inline metadata), and CC-BY-4.0 provenance (`meta`).
- **Resolved-bundle query engine**: Single-call lookup (`srd_get`) that returns a root entity plus its depth-1 (configurable `0..2`) referenced mechanical rules under a deterministic token budget with a 3-tier priority scheme and anti-hub guard—eliminating N+1 lookup chatter.
- **Three thin agent surfaces over one read-only engine**:
  - **CLI** (`bin/srd`) — Markdown or JSON output (Stage 1 retrieval + Stage 2 `rule`, `character`, `encounter`)
  - **Stdio MCP Server** (`bin/srd-mcp` / `bin/srd-engine-mcp`) — newline-delimited JSON-RPC 2.0 with 5 Stage 1 tools (or all 8 Stage 1 + Stage 2 tools via `bin/srd-engine-mcp` / `--engine`) + MCP resources
  - **Drop-in Agent Skill** (`skills/srd-2024/SKILL.md`) — progressive disclosure, resolved-bundle & Stage 2 neuro-symbolic playbook
- **Stage 2 Neuro-Symbolic Rules Compiler & Engine (`dist/rules.json`, `src/srd2024/engine/`)**: Offline deterministic prose-to-IR compiler with explicit `full` / `partial` / `narrative` coverage grading (`dist/web/rules-coverage.json`), deterministic SRD 5.2 character validator/statblock compiler, and pure JSON-serializable combat state machine (all 8 weapon masteries, all 15 conditions, spells, concentration, death saves, seeded RNG).
- **Compiled Markdown cards (`dist/cards/`)**: 2,029 token-tight Markdown + YAML frontmatter files with relative cross-reference links and `dist/cards/INDEX.md` for pure file-reading agents.
- **Zero-server static web exports (`dist/web/`)**: Lean JSON catalog, compact directed graph, and lazy per-type card shards for browser-side explorers and bundle inspectors.

---

## Quickstart

### 1. Build (or Rebuild) Artifacts

```bash
./bin/srd-build
```

Generates deterministic outputs under `dist/`:
- `dist/srd2024.sqlite` — read-only query database
- `dist/cards/INDEX.md` & `dist/cards/<type>/<slug>.md` — 2,029 Markdown cards
- `dist/web/index.json`, `dist/web/graph.json`, `dist/web/types/<type>.json` — static web bundle
- `dist/manifest.json` — inventory, counts, SHA-256 `source_hash`, and attribution

### 2. Query via CLI (`bin/srd`)

```bash
# Discover all 25 resource types and filterable facet keys
./bin/srd list

# Filter spells by facets (AND across keys, OR across repeated keys)
./bin/srd list --type spells --filter level=3 --filter class=wizard --filter school=evocation

# Ranked FTS5 search (handles straight & curly apostrophes + punctuation safely)
./bin/srd search "Dragon's" --limit 5

# Fetch a single-shot resolved bundle (entity + depth-1 mechanical rules under a token budget)
./bin/srd get equipment:longsword --depth 1 --max-tokens 2000

# Reverse cross-reference lookup ("which weapons have Sap mastery?")
./bin/srd graph weapon-mastery-properties:sap --direction in

# Batch-validate a character build or encounter roster with links, advisories & provenance
./bin/srd validate species:elf subspecies:elven-lineage-high-elf classes:wizard spells:fireball shield nonexistent-xyz --format json
```

Every subcommand supports `--format markdown` (default) or `--format json`.

#### Database Path Resolution (`bin/srd` & `bin/srd-mcp`)
1. `--db <path>` CLI flag
2. `SRD2024_DB` environment variable
3. Default `<repo_root>/dist/srd2024.sqlite`

The runtime engine always opens SQLite strictly read-only (`file:<path>?mode=ro`, `uri=True`).

---

## Stage 2 Quickstart: Deterministic Rules Compiler & Engine

Stage 2 adds an offline, deterministic **neuro-symbolic rules layer** (`dist/rules.json`, `src/srd2024/engine/`) so agents translate intent and narrate outcomes while Python executes every SRD 5.2 calculation, mastery, condition, spell slot, and dice roll.

### 1. Build Compiled Rules IR (`bin/srd-rules-build`)

```bash
./bin/srd-rules-build
```

Emits deterministic Stage 2 artifacts (also triggered automatically at the end of `./bin/srd-build`):
- `dist/rules.json` — compiled Rules IR across weapon masteries, conditions, equipment, spells, monsters, and character creation tables, with explicit `full` / `partial` / `narrative` coverage & provenance.
- `dist/web/rules-coverage.json` — lean static coverage manifest for dashboards and audits.

### 2. Inspect Rules IR, Compile Characters & Run Encounters (`bin/srd`)

```bash
# Inspect global compiled rules coverage or a single entity's typed Rules IR
./bin/srd rule --coverage
./bin/srd rule spells:fireball --format json

# Validate & compile a 2024 CharacterBuildSpec JSON into an authoritative statblock
./bin/srd character ./character-spec.json --format markdown
./bin/srd character --spec '{"name":"Aldric","species":"human","background":"soldier","background_asi":{"str":2,"con":1},"class":"fighter","level":1,"ability_method":"standard_array","base_abilities":{"str":15,"dex":13,"con":14,"int":8,"wis":12,"cha":10},"equipment":{"armor":"chain-mail","shield":true,"weapons":["longsword"]},"weapon_mastery_weapons":["longsword"]}' --format json

# Advance a deterministic SRD 5.2 encounter (stateless --state / --out-state round-trip)
./bin/srd encounter --intent '{"type":"start_encounter","seed":42,"combatants":[{"id":"g1","side":"enemy","monster":"goblin-warrior","position":{"x":5,"y":0}},{"id":"g2","side":"party","monster":"goblin-warrior","position":{"x":0,"y":0}}]}' --out-state /tmp/enc-state.json --format markdown
./bin/srd encounter --state /tmp/enc-state.json --intent '{"type":"end_turn"}' --out-state /tmp/enc-state.json --format json
```

#### Rules IR Path Resolution (`bin/srd`, `bin/srd-mcp`, `bin/srd-engine-mcp`)
1. `--rules <path>` CLI flag
2. `SRD2024_RULES` environment variable
3. Default `<repo_root>/dist/rules.json`

### 3. Stage 2 MCP Server (`bin/srd-engine-mcp` / `bin/srd-mcp --engine`)

- Default `bin/srd-mcp` preserves the exact 5 Stage 1 tools in `tools/list` for strict backwards compatibility while accepting `tools/call` for all 8 tools.
- Launch **`bin/srd-engine-mcp`** (or `bin/srd-mcp --engine`, or set `SRD2024_ENGINE=1`) to advertise all **8 MCP tools** and Stage 2 resources:
  - Tools 6–8: `srd_rule`, `srd_compile_character`, `srd_encounter` (supports both stateless `state` and server-side `session_id` caching)
  - Resources: `srd://rules/coverage` (`application/json`) and `srd://rule/<type>/<slug>` (`application/json`)

```json
{
  "mcpServers": {
    "srd-2024-engine": {
      "command": "/path/to/opendm-engine/bin/srd-engine-mcp",
      "args": []
    }
  }
}
```

---

## Stage 3 Quickstart: Multi-Agent Tabletop & Model Eval Arena

Experimental: arena scoring and isolation fixes are in progress. Do not run the arena or srd-mcp --arena with a model API key set in your environment.

Stage 3 adds a deterministic, partial-observability **Multi-Agent SRD 5.2 Tabletop & Model Evaluation Arena** (`src/srd2024/arena/`, `bin/srd-arena`, `bin/srd arena`) strictly on top of the Stage 2 rules engine. Agents (offline deterministic bots or live LLMs over pure Python stdlib `urllib.request`) never roll dice or mutate state—every combat action is adjudicated by `srd2024.engine.combat.step()`, scored quantitatively (`0–100` across outcome, rules legality, tactical execution, and party coordination), and verifiable via 100% deterministic SHA-256 trace replay.

Off-turn reaction spells such as Shield, sent through `srd encounter` or `srd_encounter`, are accepted only when the encounter state already has a `reaction_window` naming that caster. The engine does not open that window when an attack hits; the caller has to set it. On the caster's own turn a reaction spell still spends their reaction.

### 1. List Scenarios, Run Matches & Replay Traces (`bin/srd-arena` / `bin/srd arena`)

Both `./bin/srd-arena <subcommand>` and `./bin/srd arena <subcommand>` support identical flags and 1:1 JSON parity:

```bash
# Inspect built-in SRD 5.2 arena scenarios (goblin-ambush, crypt-of-ghouls, ruined-keep, wyrmling-lair)
./bin/srd-arena scenarios
./bin/srd arena scenarios --format json

# Run a single deterministic match and save a full MatchTranscript trace
./bin/srd-arena run wyrmling-lair \
  --party-agent heuristic-tactical \
  --enemy-agent heuristic-tactical \
  --seed 42 \
  --out-trace /tmp/wyrmling-trace.json \
  --format markdown

# Replay a saved transcript and assert byte-identical deterministic digest parity (exit 0 on match)
./bin/srd-arena replay /tmp/wyrmling-trace.json --format markdown

# Run the multi-seed, multi-scenario evaluation leaderboard across offline drivers
./bin/srd-arena bench \
  --scenarios goblin-ambush,crypt-of-ghouls,wyrmling-lair \
  --agents heuristic-tactical,greedy,random \
  --enemy-agent heuristic-tactical \
  --seeds 1,2,3 \
  --out-json /tmp/arena-bench.json
```

`bench` prints one progress line per finished match to stderr, with an elapsed time and a rough ETA:
`[bench 7/90] anthropic:claude-opus-5-5 crypt-of-ghouls seed 7: party in 4 rounds, composite 81.20, 0 violations | 18m02s elapsed, ETA 3h33m`.
stdout keeps only the report. Add `--matches-jsonl PATH` to append each match summary as soon as it finishes, so a
long LLM bench keeps its finished matches if it's stopped. `--quiet` turns the progress lines off.

Paid LLM contenders can be capped so spend can't go over:
```sh
bin/srd-arena bench ... --budget-usd 150 --budget-ledger runs/ledger.jsonl --budget-ledger-init   # first process
bin/srd-arena bench ... --budget-usd 150 --budget-ledger runs/ledger.jsonl                        # the others
```
- Before each paid match starts, its per-match limit is reserved in the shared ledger, under a lock. The limit is
  set per model (jev $1, sol/grok $8, astra $15, neon $20), or by `--budget-match-usd` for all of them.
  The reservation succeeds only if spent plus reserved plus the new reservation stays within the cap.
- Every API attempt is checked first against its worst case: input bounded by the request's size, output by its
  `max_tokens` cap. A match that would pass its limit is stopped before the call.
- When the match ends, finished or stopped, its reservation settles to the metered cost.
- Usage that's missing, unreported or invalid, unparseable replies, timeouts and 5xx retries are charged at the
  worst case. No call is ever charged more than its worst case, and no match more than its reservation.
- The ledger fails closed. A missing, corrupt or truncated file, a negative amount or a different cap stops paid work.
- Prices come from `src/srd2024/arena/budget.py`; override them with `--price MODEL=IN/OUT` (USD per million tokens).
- Claude: `claude-code:<model>` (e.g. `claude-code:claude-opus-5-5`) runs each decision through the Claude Code CLI
  (`claude -p`, no tools, no MCP, no settings) on a claude.ai Pro/Max login, priced at 0. It refuses API-key and
  Console logins. `anthropic:<model>` calls the Messages API, which bills API credits even with an `ant` sign-in, so
  under a cap it needs `--price`.

An LLM `--enemy-agent` is metered the same way. Under a cap it needs a price and a per-match limit, or the bench
refuses to start. Each match reserves the contender's limit plus the enemy's in one reservation, and every match pays
for the enemy, offline contenders included. If the enemy's provider fails or the enemy goes over its match limit,
every remaining contender stops (`enemy_out_of_credits`, `enemy_match_budget`, ...).

A contender stops cleanly, with its finished matches kept and listed under "Stopped Contenders", if:
- its provider reports no credits or quota (HTTP 402, or a quota or billing error), or a Claude subscription limit, or
- its API key is missing, or
- it fails three decisions in a row even after retries (429, 5xx and timeouts are retried with backoff), or
- the budget can't cover its next match.

The other contenders keep running.

### 2. Evaluate Live LLM Drivers (Zero External SDKs — Pure Stdlib `urllib.request`)

The value of `--api-key-env` (or the provider's default key variable) is sent only to `--api-base`. Use `https` except on loopback (`127.0.0.1`, `localhost`, `::1`). Redirects are refused, and these calls ignore `HTTP_PROXY` / `HTTPS_PROXY`. Put the key in a dedicated variable, not a general cloud secret.

```bash
# OpenAI-compatible endpoint (OpenAI, OpenRouter, Ollama, vLLM, LM Studio, etc.)
OPENAI_API_KEY=... ./bin/srd-arena run goblin-ambush \
  --party-agent openai-compat:gpt-4o-mini \
  --enemy-agent heuristic-tactical \
  --seed 7

# Local Ollama / vLLM endpoint (API key optional on localhost)
./bin/srd-arena run goblin-ambush \
  --party-agent openai-compat:llama3.2 \
  --api-base http://127.0.0.1:11434/v1 \
  --enemy-agent heuristic-tactical

# Anthropic Messages API
ANTHROPIC_API_KEY=... ./bin/srd-arena run crypt-of-ghouls \
  --party-agent anthropic:claude-sonnet-5-5 \
  --enemy-agent heuristic-tactical

# Google Gemini generateContent API
GEMINI_API_KEY=... ./bin/srd-arena run wyrmling-lair \
  --party-agent gemini:gemini-4-neon \
  --enemy-agent heuristic-tactical

# OpenAI (current models: sends max_completion_tokens, no temperature)
OPENAI_API_KEY=... ./bin/srd-arena run goblin-ambush \
  --party-agent openai:gpt-6.2-astra \
  --enemy-agent heuristic-tactical

# xAI Grok (api.x.ai; reasoning-sized token and timeout floors)
XAI_API_KEY=... ./bin/srd-arena run crypt-of-ghouls \
  --party-agent xai:grok-4.7 \
  --enemy-agent heuristic-tactical

# TypeSafe AI Jev (calibrated choice over generated legal candidates; party seat only, no table talk)
TYPESAFE_API_KEY=... ./bin/srd-arena run wyrmling-lair \
  --party-agent typesafe:jev-1.14.0 \
  --enemy-agent heuristic-tactical
```

### 3. Stage 3 MCP Server Mode (`bin/srd-mcp --arena` / `SRD2024_ARENA=1`)

- Default `bin/srd-mcp` preserves the exact **5 Stage 1 tools** in `tools/list`.
- `bin/srd-engine-mcp` / `bin/srd-mcp --engine` / `SRD2024_ENGINE=1` preserves the exact **8 Stage 1 + Stage 2 tools** in `tools/list`.
- Launch **`bin/srd-mcp --arena`** (or set `SRD2024_ARENA=1`, or `bin/srd-engine-mcp --arena`) to advertise and enable all **11 MCP tools** (`srd_arena_scenarios`, `srd_arena_run`, `srd_arena_bench` added) plus the `srd://arena/scenarios` resource. Arena tools and that resource are neither advertised nor callable unless that flag is set. Paid LLM drivers over MCP also require `--arena-allow-llm` or `SRD2024_ARENA_ALLOW_LLM=1` at server start. The `scenario` argument accepts a built-in id or inline JSON (64KB cap), never a filesystem path.

```json
{
  "mcpServers": {
    "srd-2024-arena": {
      "command": "/path/to/opendm-engine/bin/srd-mcp",
      "args": ["--arena"]
    }
  }
}
```

---

## Stage 4 Quickstart: Human-in-the-Loop Play, DST Fuzzing & Mutation Testing

Stage 4 adds **interactive human-in-the-loop tabletop play** on top of the Stage 3 arena plus two pure-stdlib **adversarial engine assurance** harnesses (`bin/srd-dst` and `bin/srd-mutate`).

### 1. Interactive Tabletop Play (`bin/srd-arena play` / `bin/srd arena play`)

Play any SRD 5.2 scenario directly in the terminal with an ASCII 5-ft tactical HUD. Opposing observations and the human menu show HP bands only: they do not include the other side's exact HP, temporary HP, AC, save DC, or spell slots. Numbered legal actions, party `table_talk` (`say <msg>`), optional natural-language intent translation (`--nl-driver`), and `replay`-verifiable traces are included. On a natural-language turn the trace keeps what the player typed: `player_input` and `nl_driver` on the action (or on the violation, if the engine rejected the translated intent), and `nl_driver` on `rejected_inputs` rows the translator declined. Replay ignores both keys. Checkpoints store RNG state and exact HP for the player's own resume; they are not a shareable view, and `--resume` uses the drivers from the current command line rather than whatever the file names. `--save` and `--out-trace` refuse to overwrite an existing file unless `--force` is set. The `human` driver is only available in this interactive play command.

```bash
# Play 1 adventurer alongside AI companions (with live party table_talk)
./bin/srd-arena play goblin-ambush --as pc-bram --seed 42 --out-trace /tmp/bram-session.json

# Play as the entire party or run the monsters as DM against an AI party
./bin/srd-arena play crypt-of-ghouls --as party --seed 7
./bin/srd-arena play goblin-ambush --as dm --seed 42

# Mix arbitrary human + AI/LLM seats at one table
./bin/srd arena play crypt-of-ghouls \
  --seat pc-aldric=human \
  --seat pc-lyra=heuristic-tactical \
  --seat pc-dorian=greedy

# Pause with 'save' or 'quit' and resume seamlessly later
./bin/srd-arena play goblin-ambush --as pc-bram --save /tmp/ckpt.json
./bin/srd-arena play --resume /tmp/ckpt.json --out-trace /tmp/resumed-trace.json
./bin/srd-arena replay /tmp/resumed-trace.json
```

#### Local browser tabletop (`bin/srd-web`)

The same table in a browser: a clickable 5-ft grid (click a square to move, a combatant to target it), the legal action menu, a status sidebar, the combat log, Save / Quit / Export buttons, and an order box when `--nl-driver` is set. It takes the same flags as `play` and runs the same session loop, so traces have the same format and pass `srd-arena replay`.

On a party seat, Party cards, the status panel and token tooltips show each PC's class and level. Clicking a party card or token opens a read-only character sheet (`GET /api/sheet?id=<pc>`; Esc closes it) and never moves or targets. The Short Rest screen between dungeon rooms shows each PC's class, HP bar, conditions, slots, class resources (and which a Short Rest restores), Magic Initiate free casts, and the expected HP from the Hit Dice you pick. Number keys pick Legal Actions rows (type two digits for rows 10+). A DM seat gets none of the party detail.

```bash
./bin/srd-web goblin-ambush --as pc-bram --seed 42 --save /tmp/ckpt.json --out-trace /tmp/web-trace.json
# srd-web: ... Open this URL (it carries this launch's token):
# http://127.0.0.1:41237/#token=...
./bin/srd-arena replay /tmp/web-trace.json
```

It is local-only: it binds `127.0.0.1` (any other `--host` is refused), every API call needs the per-launch token from the URL fragment, the Host and Origin must be `127.0.0.1:<port>` or `localhost:<port>`, POSTs are small JSON bodies validated against the legal menu, and the `--save` / `--out-trace` paths are fixed at launch with the CLI's `--force` overwrite rule. The page lives in `web/tabletop/` and is not on the public site's allowlist.

### 2. Deterministic Simulation Testing (`bin/srd-dst`) & AST Mutation Testing (`bin/srd-mutate`)

```bash
# Run seeded deterministic simulation testing & universal SRD 5.2 invariant checks
./bin/srd-dst --seeds 50 --max-steps 50 --format markdown

# Run isolated, non-destructive AST mutation testing against the Stage 2 rules engine
./bin/srd-mutate --target dice --limit 15 --format markdown
```

---

## AI DM Layer & Hosted Playtest Gateway

These sit on top of the rules engine. The engine still owns every roll and rule; nothing here changes combat.

- **AI DM layer (`src/srd2024/dm/`)**: the non-combat layer around `engine/combat.py`: module format, visibility (fog of war), interactive objects, exploration, a story director, and a narrator. The contracts are in [`docs/dm/CONTRACTS.md`](docs/dm/CONTRACTS.md), and the narrator spec is [`docs/AGENT-NARRATOR-SPEC.md`](docs/AGENT-NARRATOR-SPEC.md). In the browser tabletop: `bin/srd-web ... --dm-module <module> --director --narrator offline` (or a live narrator spec; see `bin/srd-web --help`). A live narrator makes paid model calls; `bin/srd-with-gemini-key` runs a command with the Gemini key in its environment only, and `bin/srd-dm-narrator-smoke` is a live (paid) smoke run.
- **Hosted playtest gateway (`src/srd2024/gateway/`, `bin/srd-gateway`)**: invite-only, one `srd-web` child per tester, bound to `127.0.0.1` unless `--bind` says otherwise. It deploys nothing; TLS and hosting are in front of it ([`docs/hosting.md`](docs/hosting.md)). Example configs are `docs/gateway*.example.json`. `bin/killctl` is its kill switch: with it on, every route answers 503 and every child stops. `gateway/demo_front.py` is the signed front for OpenDM's browser demo, in front of one session of the OpenDM game.
- **OpenDM** (the AI game master and its adventures) is developed separately and pins this repository, by commit, as its rules engine.

---

## Stdio MCP Server (`bin/srd-mcp`)

`bin/srd-mcp` implements a pure-stdlib JSON-RPC 2.0 MCP server over newline-delimited JSON on `stdin`/`stdout` (with errors strictly on `stderr`).

### Client Configuration Example

```json
{
  "mcpServers": {
    "srd-2024": {
      "command": "/path/to/opendm-engine/bin/srd-mcp",
      "args": []
    }
  }
}
```

Or pass an explicit database path via `"args": ["--db", "/path/to/srd2024.sqlite"]` or `env.SRD2024_DB`.

### Exposed MCP Methods, Tools & Resources

- **Lifecycle:** `initialize`, `notifications/initialized`, `ping`
- **Tools (`tools/list`, `tools/call`):**
  1. `srd_search` — ranked FTS5 search returning compact stubs (`id`, `type`, `name`, `summary`)
  2. `srd_get` — token-budgeted resolved-bundle fetch (`depth` `0..2`, `max_tokens` `200..16000`, `include_inbound`, `rels`)
  3. `srd_list` — 25-type catalog discovery or facet-filtered entity listing
  4. `srd_graph` — outgoing/inbound/both cross-reference graph traversal (`depth` `1..2`, optional `rel`)
  5. `srd_validate` — batch identifier validation (`valid` / `ambiguous` / `invalid`), inter-entity links, structural & feat-prerequisite advisories, and dataset provenance
- **Resources (`resources/list`, `resources/templates/list`, `resources/read`):**
  - `srd://meta` — JSON provenance, metadata, and resource catalog
  - `srd://card/<type>/<slug>` — full compiled Markdown card with YAML frontmatter

---

## Agent Skill (`skills/srd-2024/SKILL.md`)

Point your agent runtime at [`skills/srd-2024/SKILL.md`](skills/srd-2024/SKILL.md) to teach progressive disclosure (`srd_list`/`srd_search` -> `srd_get` resolved bundles -> `srd_graph` reverse lookups -> `srd_validate` build verification), canonical `type:slug` disambiguation, and the file-only `dist/cards/` fallback.

---

## Architecture Overview

```text
data/raw/2024/en/*.json (25 upstream files, 2,029 entities)
        │
        ├──▶ bin/srd-build (src/srd2024/compiler/)
        │    ┌──────────────────────────────────────────────────────────┐
        │    │ dist/srd2024.sqlite   (entities, facets, edges, FTS5)    │
        │    │ dist/cards/<type>/    (2,029 Markdown + YAML cards)      │
        │    │ dist/web/             (index.json, graph.json, types/*)  │
        │    │ dist/manifest.json    (inventory, counts, SHA-256 hash)  │
        │    └──────────────────────────────────────────────────────────┘
        │
        └──▶ bin/srd-rules-build (src/srd2024/rules_compiler/)
             ┌──────────────────────────────────────────────────────────┐
             │ dist/rules.json            (typed Rules IR + coverage)   │
             │ dist/web/rules-coverage.json (static coverage manifest)  │
             └──────────────────────────────────────────────────────────┘
                        │  strictly read-only (zero runtime LLM required for Stage 1+2)
                        ▼  src/srd2024/engine/ + arena/ + runtime/ + dm/ + gateway/
   bin/srd (CLI + arena) │ bin/srd-arena │ bin/srd-mcp (5 / --engine 8 / --arena 11 tools) │ bin/srd-engine-mcp │ skills/srd-2024/SKILL.md
```

See [`docs/STAGE2-SPEC.md`](docs/STAGE2-SPEC.md) for the Stage 2 rules IR, character compiler, combat state machine, and agent surface contract, and [`docs/STAGE3-SPEC.md`](docs/STAGE3-SPEC.md) for the Stage 3 multi-agent tabletop arena, driver architecture, quantitative scorer, and trace replay contract.

### Identifier Resolution & Resolved-Bundle Packing
- **Canonical IDs:** `<type>:<slug>` (disambiguates all 53 cross-type slug collisions such as `spells:shield` vs `equipment:shield` and `classes:druid` vs `monsters:druid`).
- **Resolution order:** exact canonical ID -> exact `/api/2024/...` URL -> bare slug (returns explicit `ambiguous` with sorted candidates if >1 match) -> normalized exact name -> `not_found` with top 5 search suggestions.
- **3-tier bundle priority + anti-hub guard:** Dependencies sort by `(hop ASC, tier ASC, id ASC)`. Tier 1 core mechanics (`conditions`, `damage-types`, `weapon-mastery-properties`, `weapon-properties`, `magic-schools`, `skills`, `ability-scores`, `feats`, `poisons`, `spells`, `traits`) expand in full first; Tier 2/3 hubs larger than 400 estimated tokens automatically degrade to compact 1-line summary stubs rather than crowding out rules. Every Markdown bundle ends with `<!-- bundle: id=... depth=... tokens~=.../... full=... summary=... omitted=... -->`.

---

## Static Frontend Consumption (`dist/web/`)

Static web apps (interactive SRD explorers, cross-reference graph visualizers, resolved-bundle inspectors) can consume `dist/` directly as read-only static JSON with zero custom backend:

- `dist/manifest.json` — entry manifest, counts, CC-BY-4.0 attribution string, and resource type metadata.
- `dist/web/index.json` — lean sorted catalog of all 2,029 entities (`id`, `type`, `slug`, `name`, `summary`, `facets`, `tier`, `card_tokens_est`, `out_deg`, `in_deg`, `card_path`) for instant client-side search and facet filtering.
- `dist/web/graph.json` — compact directed graph (`nodes` map + sorted `[src_id, dst_id, rel, meta]` edge tuples) supporting client-side BFS, reverse lookups, and ego-graphs.
- `dist/web/types/<type>.json` — 25 lazy-loaded per-type shards containing `card_body_md` and `refs`, enabling full browser-side resolved-bundle parity using the same token estimator (`Math.ceil(text.length / 4)`) and anti-hub rule (`tier === 1 || card_tokens_est <= 400`).

The static explorer under `web/` loads a different set of those files on each route:

| Route | What it fetches beyond the shell | Gzipped |
|---|---|---:|
| `#/` Explorer | `dist/manifest.json` and `dist/web/index.json` | about 1 KB and 85 KB |
| `#/e/<id>` Card | the explorer files, then one `dist/cards/<type>/<slug>.md` | a card is a few KB |
| `#/bundle/<id>` Inspector | the explorer files, then `dist/web/graph.json` and only the type shards the bundle touches | graph about 71 KB; a depth-1 bundle such as Longsword adds about 105 KB, that graph included |
| `#/graph/<id>` Graph | the explorer files, then `dist/web/graph.json`, `web/lib/ego.js`, `web/lib/graph-view.js`, `web/lib/bundle.js`, and `web/lib/inspector-data.js` | about 83 KB. No type shards |
| `#/replay`, `#/replay/<id>?step=N` Replay | the explorer files, then `web/lib/replay-*.js`, `dist/replays/index.json`, and the chosen `dist/replays/<id>.trace.json` | a few KB each |

Sizes are gzip -9 at the time of writing and move with each build. `graph.json` and the type shards are not requested on the explorer route. The graph view draws at most 80 nodes from that file.

The replay viewer steps through arena traces on a 5-ft grid. It reads the committed traces through `dist/replays/`, which `python3 scripts/build_replay_index.py` regenerates from the traces git tracks under `examples/sessions/` (run it after committing a new trace; `--check` reports a stale copy). A local `.trace.json` can also be opened or dropped onto the page; it is read with `FileReader` and never leaves the browser. A trace is shown only when it validates as schema_version `"4"` and stepping through every action reproduces its `final_state`. `PYTHONPATH=src python3 scripts/check_trace_replay.py` replays every committed trace. Traces kept in `examples/sessions/legacy-engine/` no longer replay on the current rules, and the check pins where each one diverges (see that folder's README).

See [`docs/SPEC.md`](docs/SPEC.md) for the complete schema and contract specification.

---

## Public site

The static explorer will be served at **https://engine.opendm.dev/** (Cloudflare Pages) once live. The old GitHub Pages site is retired.

The published tree is a sibling layout (`web/`, `dist/`, `bin/`, and `skills/srd-2024/SKILL.md`, plus the generated `sitemap.xml` and `robots.txt` at the root) built from an allowlist by `scripts/site_files.py` and checked by `scripts/check_site.sh`. Every card is listed in `dist/cards/INDEX.md` and in the sitemap. CI (`.github/workflows/ci.yml`) runs the tests on pull requests and on pushes to `main`; it does not deploy.

The publish check and who owns the kill switch are in [`docs/SECURITY-PAGES.md`](docs/SECURITY-PAGES.md). The deployment decision is [ADR 0002](docs/adr/0002-pages-deploy-gates.md).

---

## Attribution & Licensing

### This Repository (MIT)

The code and packaging in this repository are licensed under the [MIT License](LICENSE), Copyright (c) 2026 Mischief Dev LLC. The agent skill in [`skills/srd-2024/`](skills/srd-2024/) is also available under [MIT-0](skills/srd-2024/LICENSE). The MIT license does not cover the SRD 5.2 content, which stays under CC-BY-4.0 (below and [`NOTICE`](NOTICE)).

### Underlying SRD 5.2 Content (CC-BY-4.0)

> This work includes material from the System Reference Document 5.2 (“SRD 5.2”) by Wizards of the Coast LLC, available at https://www.dndbeyond.com/srd. The SRD 5.2 is licensed under the Creative Commons Attribution 4.0 International License, available at https://creativecommons.org/licenses/by/4.0/legalcode.

### Upstream Structured Dataset (MIT)

Raw 2024 English JSON files under `data/raw/2024/en/` are mirrored from [`5e-bits/5e-srd-api`](https://github.com/5e-bits/5e-srd-api) (`packages/5e-database/src/2024/en`, commit `8a339e73ed5bba9ffec2ad6be9e76b5afa9c1b24`, `5e-database` `v7.10.0`), licensed under the **MIT License** (see [`data/raw/LICENSE.md`](data/raw/LICENSE.md), [`data/raw/ATTRIBUTION.md`](data/raw/ATTRIBUTION.md), and [`data/raw/PROVENANCE.json`](data/raw/PROVENANCE.json)).
