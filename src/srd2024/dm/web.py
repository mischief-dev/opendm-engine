"""AI DM web API and static client for `bin/srd-web --dm-module <path|fixture>` (#224, WP4).

This is the browser front of an AI DM one-shot: a lobby (pick 1..max_party seats, a
prefab for each, human or AI), then per-viewer fog-of-war play. The engine
(`srd2024.dm.exploration`, worker C, #220) owns every mechanic. This module only
validates requests, steps the engine, runs the AI seats, and filters every response to
the one viewer who asked.

Security model: exactly the local tabletop's (`srd2024.arena.web_server`). The request
handler subclasses the tabletop's `_Handler`, so the loopback bind, the per-launch bearer
token, the Host / Origin / Sec-Fetch-Site checks, JSON-only bounded bodies and the
in-memory static allowlist are the same code. Gateway mode is not offered here.

Endpoints (all need the bearer token; POSTs also need a matching Origin):

- `GET  /api/dm/lobby` -> module title, `settings.min_party` / `max_party`, prefabs (id and
  name only), whether a session has started, and the human seats if it has.
- `POST /api/dm/start {seats: [{seat_id, prefab_id, seat: "human"|"ai"}]}` -> starts the
  session once. Prefab characters only; custom characters are deferred.
- `GET  /api/dm/view?viewer=<seat_id>` -> that human seat's `PlayerView`, plus its controls.
- `POST /api/dm/intent {viewer, intent}` -> the intent's `actor_id` must be `viewer`, a
  human seat. The engine steps, AI seats then run until a human seat is up, and the reply
  carries only that viewer's deltas, hooks and (reduced) events.
- `POST /api/dm/decision {viewer, decision_id, option}` -> director only (`dm_stub=False`,
  404 otherwise): a human seat answers a crisis decision, or gives up at any time.
- `POST /api/dm/say {viewer, text}` -> a proposed intent for that human seat, or a fixed
  ask-again message (`dm.intent_mapper`). Read-only: it never steps the engine.
- `GET  /api/dm/table` -> the `TableView` (party union; still player-safe).

There is no DM view over HTTP.

Model narration (#253, `--narrator llm`): template lines go out first, and guarded model text
replaces them later through `view` (`narration_rev`). See `srd2024.dm.llm_narrator`.

Narration (#238): `view` carries the viewer's whole Chronicle so far and `intent` only its new
lines, both as `narration: [{speaker, beat, line: NarrationLine}]`. See `srd2024.dm.narration`.

Leak rule: nothing a player receives contains a hidden tile, an unseen token, a hidden
object, an unrevealed secret, or module story / secret text. Engine error strings are
scrubbed of module ids and names before they leave (`scrub_error`).
"""

from __future__ import annotations

import argparse
import copy
import functools
import re
import secrets
import sys
import threading
from collections import deque
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from srd2024.arena.web_server import _MIME, BIND_HOST, MAX_COORD_FT, WEB_ROOT, ApiError, _Handler

from . import director as _director
from .contracts import TALK_TEXT_MAX
from .dm_stub import stub_choice_emit
from .intent_mapper import ASK_AGAIN, SAY_TEXT_MAX, map_text
from .llm_narrator import Job, LiveChronicle, LiveNarrator, NarratorConfigError, check_config, check_key, final_job
from .module import ModuleError, load_fixture, load_module
from .narration import NARRATOR_SETTINGS, ViewerChronicle

DM_MAX_BODY_BYTES = 4 * 1024
AI_MAX_STEPS = 200
MAX_ID_CHARS = 64
MAX_ERROR_CHARS = 200
SEAT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩﻿]")
GENERIC_REFUSAL = "The engine refused that intent."
UNKNOWN_OBJECT_DETAIL = "There's nothing like that here."

# URL path -> file under web/. Nothing else is served in DM mode.
DM_STATIC_FILES: dict[str, str] = {
    "/": "dm/index.html",
    "/index.html": "dm/index.html",
    "/dm/index.html": "dm/index.html",
    "/dm/dm.js": "dm/dm.js",
    "/dm/dm-model.js": "dm/dm-model.js",
    "/dm/dm-map.js": "dm/dm-map.js",
    "/dm/dm-crisis.js": "dm/dm-crisis.js",
    "/dm/dm-chronicle.js": "dm/dm-chronicle.js",
    "/dm/dm-poll.js": "dm/dm-poll.js",
    "/dm/dm-say.js": "dm/dm-say.js",
    "/dm/dm.css": "dm/dm.css",
    "/styles.css": "styles.css",
}

# Exploration intents (contracts.py) and the minimal combat set the client sends.
_EXPLORATION_KEYS: dict[str, set[str]] = {
    "move": {"type", "actor_id", "to"},
    "interact": {"type", "actor_id", "object"},
    "wait": {"type", "actor_id"},
    "talk": {"type", "actor_id", "target_id", "text"},
    "scout": {"type", "actor_id", "toward"},
    "choose": {"type", "actor_id", "choice_id", "option_id"},
    "retreat": {"type", "actor_id", "exit_id"},
}
_COMBAT_KEYS: dict[str, set[str]] = {
    "move": {"type", "actor_id", "to"},
    "attack": {"type", "actor_id", "target_id", "weapon"},
    "end_turn": {"type", "actor_id"},
    "dodge": {"type", "actor_id"},
    "dash": {"type", "actor_id"},
    "disengage": {"type", "actor_id"},
}
_OBJECT_KEYS = {"actor_id", "object_id", "action", "tool"}
_REJECTION_KEYS = ("event_id", "actor_id", "object_id", "action", "reason", "detail")

# Engine events a player may see, and the data fields each may carry.
_EVENT_DATA: dict[str, tuple[str, ...]] = {
    "moved": ("to", "cost_ft"),
    "waited": (),
    "talked": ("target_id", "first"),
    "scouted": (),
    "choice_made": ("choice_id", "option_id"),
    "retreated": ("exit_id", "complete"),
    "mode_changed": ("from", "to"),
    "object_result": (),
    "session_started": (),
}
_COMBAT_EVENT_FIELDS = ("target_id", "hit", "crit", "total", "total_damage", "outcome")  # never hp_after or target_ac
_ID_FIELDS = {"target_id"}


def load_dm_static_files(web_root: Path = WEB_ROOT) -> dict[str, tuple[bytes, str]]:
    out: dict[str, tuple[bytes, str]] = {}
    for url_path, rel in DM_STATIC_FILES.items():
        path = web_root / rel
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError(f"srd-web DM static file missing: web/{rel}")
        out[url_path] = (path.read_bytes(), _MIME[path.suffix])
    return out


def load_dm_module(source: str) -> dict[str, Any]:
    """`fixture` (the original I2 module) or a path to a module JSON file."""
    if source == "fixture":
        return load_fixture()
    path = Path(source).expanduser()
    if not path.is_file():
        raise ValueError(f"--dm-module: no such file {source!r} (or use 'fixture').")
    try:
        return load_module(path)
    except ModuleError as exc:
        raise ValueError(f"--dm-module is not a valid module: {exc}") from None


# ---------------------------------------------------------------------------
# Engine adapter (worker C's API, #220)
# ---------------------------------------------------------------------------


class ExplorationEngine:
    """Thin adapter over `srd2024.dm.exploration` and `srd2024.dm.ai_players`.

    Tests can pass any object with the same five methods (see `tests/dm_web_fake.py`).
    """

    def __init__(self, rules: Any) -> None:
        from . import ai_players, exploration  # imported lazily: the module lands with #220

        self.rules = rules
        self._x = exploration
        self._ai = ai_players

    def new_session(self, module: dict[str, Any], party: list[dict[str, Any]], seed: int) -> dict[str, Any]:
        return self._x.new_session(module, party, seed, self.rules)

    def step(self, state: dict[str, Any], intent: dict[str, Any]) -> dict[str, Any]:
        return self._x.step_exploration(state, intent, self.rules)

    def run_ai(self, state: dict[str, Any], max_steps: int) -> dict[str, Any]:
        return self._ai.run_ai_turns(state, self.rules, max_steps)

    def player_view(self, state: dict[str, Any], viewer_id: str) -> dict[str, Any]:
        return self._x.player_view(state, viewer_id)

    def table_view(self, state: dict[str, Any]) -> dict[str, Any]:
        return self._x.table_view(state)

    def emit_dm_hook(self, state: dict[str, Any], emit: dict[str, Any]) -> dict[str, Any]:
        return self._x.emit_dm_hook(state, emit)

    def can_attack(self, cs: dict[str, Any], actor_id: str, target_id: str, weapon: str) -> bool:
        return self._x.weapon_refusal(cs, actor_id, target_id, weapon) == ("", "")

    def choice_prompt_emit(self, module: dict[str, Any], choice_id: str) -> dict[str, Any]:
        return self._x.choice_prompt_emit(module, choice_id)


# ---------------------------------------------------------------------------
# Request validation
# ---------------------------------------------------------------------------


def _short_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_ID_CHARS or _CONTROL_RE.search(value):
        raise ApiError(400, f"'{label}' must be a short id string.")
    return value


def _pos(value: Any, label: str) -> dict[str, int]:
    if not isinstance(value, dict) or set(value) != {"x", "y"}:
        raise ApiError(400, f"'{label}' must be {{x, y}} in feet.")
    out = {}
    for k in ("x", "y"):
        v = value[k]
        if isinstance(v, bool) or not isinstance(v, int) or not -MAX_COORD_FT <= v <= MAX_COORD_FT:
            raise ApiError(400, f"'{label}.{k}' must be an integer number of feet.")
        if v % 5:
            raise ApiError(400, f"'{label}.{k}' must be a multiple of 5 (one square is 5 ft).")
        out[k] = v
    return out


def validate_intent(raw: Any, viewer: str, mode: str) -> dict[str, Any]:
    """Strict allowlist per intent type. The actor is always the viewer's own seat."""
    if not isinstance(raw, dict):
        raise ApiError(400, "'intent' must be an object.")
    itype = raw.get("type")
    table = _COMBAT_KEYS if mode == "combat" else _EXPLORATION_KEYS
    if not isinstance(itype, str) or itype not in table:
        raise ApiError(400, f"Unknown intent type for {mode}; use one of: {', '.join(sorted(table))}.")
    extra = set(raw) - table[itype]
    if extra:
        raise ApiError(400, f"Unknown intent field(s): {', '.join(sorted(str(k)[:32] for k in extra))}.")
    actor = raw.get("actor_id", viewer)
    if actor != viewer:
        raise ApiError(403, "That actor is not your seat.")
    out: dict[str, Any] = {"type": itype, "actor_id": viewer}
    if itype == "move":
        out["to"] = _pos(raw.get("to"), "to")
    elif itype == "interact":
        obj = raw.get("object")
        if not isinstance(obj, dict) or set(obj) - _OBJECT_KEYS:
            raise ApiError(400, "'object' must be {object_id, action, tool?}.")
        if obj.get("actor_id", viewer) != viewer:
            raise ApiError(403, "That actor is not your seat.")
        o = {"actor_id": viewer, "object_id": _short_id(obj.get("object_id"), "object.object_id"), "action": _short_id(obj.get("action"), "object.action")}
        if obj.get("tool") is not None:
            o["tool"] = _short_id(obj.get("tool"), "object.tool")
        out["object"] = o
    elif itype == "talk":
        out["target_id"] = _short_id(raw.get("target_id"), "target_id")
        text = raw.get("text")
        if not isinstance(text, str) or len(text) > TALK_TEXT_MAX:
            raise ApiError(400, f"'text' must be a string of at most {TALK_TEXT_MAX} characters.")
        out["text"] = _CONTROL_RE.sub("", text).strip()
    elif itype == "scout":
        out["toward"] = _short_id(raw.get("toward"), "toward")
    elif itype == "choose":
        out["choice_id"] = _short_id(raw.get("choice_id"), "choice_id")
        out["option_id"] = _short_id(raw.get("option_id"), "option_id")
    elif itype == "retreat":
        out["exit_id"] = _short_id(raw.get("exit_id"), "exit_id")
    elif itype == "attack":
        out["target_id"] = _short_id(raw.get("target_id"), "target_id")
        if raw.get("weapon") is not None:
            out["weapon"] = _short_id(raw.get("weapon"), "weapon")
    return out


# ---------------------------------------------------------------------------
# Per-viewer filtering
# ---------------------------------------------------------------------------


def module_secret_strings(module: dict[str, Any]) -> list[str]:
    """Ids and names that must never appear in an engine error string sent to a player."""
    out: set[str] = set()
    for key in ("cast", "objects", "secrets", "items"):
        for rec in module.get(key) or []:
            if isinstance(rec, dict):
                for f in ("id", "name"):
                    if isinstance(rec.get(f), str) and len(rec[f]) >= 3:
                        out.add(rec[f])
    return sorted(out, key=len, reverse=True)


def scrub_error(text: Any, forbidden: list[str]) -> str:
    s = _CONTROL_RE.sub("", str(text or ""))[:MAX_ERROR_CHARS]
    if not s or any(f in s for f in forbidden):
        return GENERIC_REFUSAL
    return s


def hooks_for_viewer(hooks: list[dict[str, Any]], viewer: str) -> list[dict[str, Any]]:
    """Party hooks, and viewer hooks naming this viewer. DM-scope hooks never leave."""
    out = []
    for h in hooks or []:
        scope = h.get("scope")
        if scope == "party" or (scope == "viewer" and viewer in (h.get("viewer_ids") or [])):
            out.append(copy.deepcopy(h))
    return out


def events_for_viewer(events: list[dict[str, Any]], seen_ids: set[str]) -> list[dict[str, Any]]:
    """Reduced engine events: id, turn, mode, type, and a few safe fields. Actors and
    targets the viewer can't see are blanked, so an unseen creature is never named."""
    out = []
    for ev in events or []:
        etype = str(ev.get("type") or "")[:40]
        actor = ev.get("actor_id")
        rec: dict[str, Any] = {
            "event_id": ev.get("event_id"),
            "turn": ev.get("turn"),
            "mode": ev.get("mode"),
            "type": etype,
            "actor_id": actor if isinstance(actor, str) and actor in seen_ids else None,
        }
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        kept: dict[str, Any] = {}
        if ev.get("mode") == "combat" and etype not in _EVENT_DATA:
            fields: tuple[str, ...] = _COMBAT_EVENT_FIELDS
        else:
            fields = _EVENT_DATA.get(etype, ())
            if etype == "moved" and rec["actor_id"] is None:
                fields = ()
        for f in fields:
            v = data.get(f)
            if f in _ID_FIELDS or f in ("choice_id", "option_id", "exit_id"):
                if isinstance(v, str) and (f not in _ID_FIELDS or v in seen_ids):
                    kept[f] = v[:MAX_ID_CHARS]
            elif isinstance(v, bool) or isinstance(v, int):
                kept[f] = v
            elif f in ("from", "to") and isinstance(v, str) and v in ("exploration", "combat", "ended"):
                kept[f] = v
            elif f == "to" and isinstance(v, dict) and etype == "moved":
                kept[f] = {"x": int(v.get("x", 0)), "y": int(v.get("y", 0))}
            elif f == "outcome" and isinstance(v, str):
                kept[f] = v[:32]
        rec["data"] = kept
        out.append(rec)
    return out


# ---------------------------------------------------------------------------
# The game
# ---------------------------------------------------------------------------


def _then_flush(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Queue this commit's model jobs once `fn` has returned, so after it released the game lock."""

    @functools.wraps(fn)
    def run(self: "DMGame", *args: Any) -> Any:
        try:
            return fn(self, *args)
        finally:
            self._flush_jobs()

    return run


class DMGame:
    """One module, one session, one browser. Thread-safe: every call holds the lock."""

    def __init__(
        self,
        module: dict[str, Any],
        *,
        engine_factory: Callable[[], Any],
        seed: int = 42,
        ai_max_steps: int = AI_MAX_STEPS,
        dm_stub: bool = True,  # DM STUB (default until I2). False runs dm.director instead (#237)
        narrator: str = "offline",  # "offline" (templates, #238), "off", or "llm" (needs `live`, #253)
        live: LiveNarrator | None = None,
    ) -> None:
        if narrator not in NARRATOR_SETTINGS:
            raise ValueError(f"the AI DM narrator must be one of: {', '.join(NARRATOR_SETTINGS)}.")
        if (narrator == "llm") != (live is not None):
            raise ValueError("the llm narrator needs a LiveNarrator, and no other narrator takes one.")
        self.narrator = narrator
        self.live = live
        self._jobs: dict[str, Job] = {}  # this commit's model work by seat; only touched under the lock
        self._ready: deque[Job] = deque()  # finished jobs, queued after the lock is released
        self._chronicles: dict[str, ViewerChronicle] = {}  # per human seat; never part of the game state
        self._told: dict[str, int] = {}  # per human seat: see `_tell`
        self.module = module
        self.seed = int(seed)
        self.ai_max_steps = int(ai_max_steps)
        self._engine_factory = engine_factory
        self._engine: Any = None
        self.state: dict[str, Any] | None = None
        self.lock = threading.Lock()
        self._forbidden = module_secret_strings(module)
        self.dm_stub = bool(dm_stub)
        self.director: dict[str, Any] | None = None  # DM-layer state, never part of the engine state

    # -- helpers --------------------------------------------------------------

    @property
    def engine(self) -> Any:
        if self._engine is None:
            try:
                self._engine = self._engine_factory()
            except ImportError:
                raise ApiError(503, "The exploration engine (#220) is not installed in this build yet.") from None
        return self._engine

    def _settings(self) -> dict[str, int]:
        st = self.module.get("settings") or {}
        return {"min_party": int(st.get("min_party", 1)), "max_party": int(st.get("max_party", 4))}

    def _seats(self) -> list[dict[str, Any]]:
        if self.state is None:
            return []
        return [
            {"seat_id": p["id"], "name": p.get("name"), "prefab_id": p.get("prefab_id"), "seat": p.get("seat")}
            for p in self.state.get("party") or []
        ]

    def _human_ids(self) -> list[str]:
        return [s["seat_id"] for s in self._seats() if s["seat"] == "human"]

    def _need_viewer(self, viewer: Any) -> str:
        if self.state is None:
            raise ApiError(409, "No session yet. Start one from the lobby.")
        if not isinstance(viewer, str) or viewer not in self._human_ids():
            raise ApiError(403, "That viewer is not a human seat at this table.")
        return viewer

    def _active(self, pv: dict[str, Any]) -> str | None:
        a = pv.get("active_actor_id")
        return a if isinstance(a, str) else None

    def _controls(self, viewer: str, pv: dict[str, Any]) -> dict[str, Any]:
        """The viewer's own options. Combat: its weapons and movement, read from its own
        combatant. Each weapon lists the enemies it can be used on from here (`targets`),
        chosen only from the enemy tokens in this viewer's own view (#232)."""
        mode = pv.get("mode")
        out: dict[str, Any] = {"your_turn": self._active(pv) == viewer, "mode": mode}
        if mode == "combat":
            cs = ((self.state or {}).get("combat") or {}).get("state") or {}
            me = (cs.get("combatants") or {}).get(viewer) or {}
            out["round"] = cs.get("round") if isinstance(cs.get("round"), int) else None
            out["movement_remaining_ft"] = me.get("movement_remaining_ft") if isinstance(me.get("movement_remaining_ft"), int) else None
            foes = [t["id"] for t in (pv.get("map") or {}).get("tokens") or [] if t.get("side") == "enemy" and t.get("detail") != "marker"]
            check = getattr(self.engine, "can_attack", None)  # test stand-ins may not have it
            out["weapons"] = [
                {
                    "slug": str(w.get("slug"))[:MAX_ID_CHARS],
                    "name": str(w.get("name") or w.get("slug"))[:80],
                    **({"targets": [f for f in foes if check(cs, viewer, f, str(w.get("slug")))]} if check else {}),
                }
                for w in me.get("weapons") or []
                if isinstance(w, dict) and w.get("slug")
            ]
        return out

    def _seen_ids(self, pv: dict[str, Any]) -> set[str]:
        ids = {s["seat_id"] for s in self._seats()}
        for t in (pv.get("map") or {}).get("tokens") or []:
            if isinstance(t, dict) and isinstance(t.get("id"), str):
                ids.add(t["id"])
        return ids

    def _stub(self, state: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """DM STUB (#224, replaced by the DM swarm at I2): open a module choice when the
        party reaches its room. Engines without `emit_dm_hook` (test stand-ins) skip it."""
        eng = self.engine
        if not self.dm_stub or not hasattr(eng, "emit_dm_hook"):
            return state, []
        emit = stub_choice_emit(state, eng.choice_prompt_emit)
        if emit is None:
            return state, []
        res = eng.emit_dm_hook(state, emit)
        if res.get("status") != "ok":
            return state, []
        return res["state"], [res]

    def _settle(self, state: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
        """DM stub (or the director) and AI seats, until neither has anything to do."""
        if self.director is not None:
            self.director, state, done, info = _director.settle(self.director, state, self.engine, self.ai_max_steps)
            return state, done, info
        results: list[dict[str, Any]] = []
        last: dict[str, Any] = {"steps": 0, "stopped": ""}
        steps = 0
        for _ in range(8):
            state, emitted = self._stub(state)
            results.extend(emitted)
            ai = self.engine.run_ai(state, self.ai_max_steps)
            results.extend(ai.get("results") or [])
            state = ai["state"]
            steps += int(ai.get("steps") or 0)
            last = ai
            if not emitted and not ai.get("results"):
                break
        return state, results, {"steps": steps, "stopped": last.get("stopped")}

    def _need_unpaused(self) -> None:
        """Intents, and free-text proposals for them, stop at a decision or a run outcome."""
        if self.director is not None and self.director["outcome"]:
            raise ApiError(409, "The run is over.")
        if self.director is not None and self.director["decision"]:
            raise ApiError(409, "Answer the open decision first.")

    def _director_fields(self, viewer: str) -> dict[str, Any]:
        if self.director is None:
            return {}
        return {"director": _director.player_state(self.director, self.state, viewer, self.engine)}  # type: ignore[arg-type]

    def _narrate(self, state: dict[str, Any], results: list[dict[str, Any]] | None = None) -> dict[str, list[dict[str, Any]]]:
        """Template narration (#238), called only after a commit. Each human seat's lines come
        from that seat's own view and filtered hooks and events (`results`, or the view's hooks at the
        start). Never raises and never changes `state`: a failure means no new lines."""
        out: dict[str, list[dict[str, Any]]] = {}
        for v in self._human_ids() if self.narrator != "off" else []:
            try:
                pv = copy.deepcopy(self.engine.player_view(state, v))
                raw = pv.get("hooks") or [] if results is None else [h for r in results for h in r.get("hooks") or []]
                events = [e for r in results or [] for e in events_for_viewer(r.get("events") or [], self._seen_ids(pv))]
                if v not in self._chronicles:
                    self._chronicles[v] = ViewerChronicle(v) if self.live is None else LiveChronicle(v)
                book = self._chronicles[v]
                out[v] = book.add(pv, hooks_for_viewer(raw, v), events)
                if self.live is not None and isinstance(book, LiveChronicle):
                    job = self._jobs.setdefault(v, Job(v, self._replace_lines))
                    self.live.stage(job, copy.deepcopy(pv), book, out[v], state.get("hooks"), self._party_prefabs())
            except Exception as exc:  # noqa: BLE001 - narration must never fail a game response
                print(f"srd-web: DM narration skipped ({type(exc).__name__})", file=sys.stderr)
        return out

    def _tell(self, viewer: str, *groups: Any) -> int:
        """The newest event this seat has been told about (#233). It counts only the seat's own
        hooks, its own map deltas (sent only when its view changed), and events in its own
        replies whose actor it sees. Never the session counter or the map snapshot's
        `event_id`: both move for things this seat can't see, such as DM-scope hooks."""
        ids = [x["event_id"] for group in groups for x in group or [] if isinstance(x.get("event_id"), int)]
        self._told[viewer] = max([self._told.get(viewer, 0), *ids])
        return self._told[viewer]

    def _tell_deltas(self, results: list[dict[str, Any]]) -> None:
        """Every seat's own map changes. A seat that didn't act gets them with its next view."""
        for v in self._human_ids():
            self._tell(v, [d for r in results if (d := (r.get("deltas") or {}).get(v))])

    def _party_prefabs(self) -> list[dict[str, str]]:
        prefabs = {p["id"]: str(p.get("name") or p["id"]) for p in self.module.get("prefabs") or []}
        return [{"name": str(s["name"] or ""), "prefab": prefabs.get(str(s["prefab_id"]), "")} for s in self._seats()]

    def _over(self) -> bool:
        return self.state is None or self.state.get("mode") == "ended" or bool(self.director and self.director["outcome"])

    def _seal_jobs(self) -> None:
        """Under the lock, once per commit. Once the run is over, only each seat's epilogue is sent (#257)."""
        if not self._over():
            self._ready.extend(self._jobs.values())
        else:
            self._ready.extend(j for j in (final_job(job, self._replace_ending) for job in self._jobs.values()) if j)
        self._jobs = {}

    def _flush_jobs(self) -> None:
        """Never under the lock, never waits and never raises."""
        while self.live is not None:
            try:
                self.live.enqueue(self._ready.popleft())
            except IndexError:
                return
            except Exception as exc:  # noqa: BLE001 - the template lines are already in place
                print(f"srd-web: DM narration job skipped ({type(exc).__name__})", file=sys.stderr)

    def _replace_lines(self, viewer: str, texts: dict[str, str]) -> int:
        """Guarded model text for one seat's existing lines. Called by a worker, with no model
        call in progress under the lock. Touches only that seat's Chronicle."""
        with self.lock:
            book = self._chronicles.get(viewer)
            return book.replace(texts) if isinstance(book, LiveChronicle) and not self._over() else 0

    def _replace_ending(self, viewer: str, texts: dict[str, str]) -> int:
        """The only change allowed after the run ends: one seat's own resolution line, once (#257)."""
        with self.lock:
            book = self._chronicles.get(viewer)
            if self.state is None or not isinstance(book, LiveChronicle) or set(texts) != {book.ending}:
                return 0
            return book.replace(texts)

    def close(self) -> None:
        if self.live is not None:
            self.live.close()

    # -- API ------------------------------------------------------------------

    def lobby(self) -> dict[str, Any]:
        with self.lock:
            return {
                "module": {"id": self.module.get("id"), "title": self.module.get("title")},
                "settings": self._settings(),
                "prefabs": [{"id": p["id"], "name": p.get("name") or p["id"]} for p in self.module.get("prefabs") or []],
                "started": self.state is not None,
                "seats": [s for s in self._seats() if s["seat"] == "human"],
            }

    @_then_flush
    def start(self, body: dict[str, Any]) -> dict[str, Any]:
        if set(body) != {"seats"}:
            raise ApiError(400, "start takes exactly {seats: [{seat_id, prefab_id, seat}]}.")
        seats = body["seats"]
        lim = self._settings()
        if not isinstance(seats, list) or not lim["min_party"] <= len(seats) <= lim["max_party"]:
            raise ApiError(400, f"Pick {lim['min_party']} to {lim['max_party']} seats.")
        prefabs = {p["id"] for p in self.module.get("prefabs") or []}
        cast_ids = {c.get("id") for c in self.module.get("cast") or []}
        party: list[dict[str, Any]] = []
        for i, s in enumerate(seats):
            if not isinstance(s, dict) or set(s) != {"seat_id", "prefab_id", "seat"}:
                raise ApiError(400, f"seats[{i}] must be exactly {{seat_id, prefab_id, seat}}.")
            sid = s["seat_id"]
            if not isinstance(sid, str) or not SEAT_ID_RE.fullmatch(sid) or sid in cast_ids or sid in (p["seat_id"] for p in party):
                raise ApiError(400, f"seats[{i}].seat_id must be a unique short lowercase slug.")
            if s["prefab_id"] not in prefabs:
                raise ApiError(400, f"seats[{i}].prefab_id is not one of this module's prefabs.")
            if s["seat"] not in ("human", "ai"):
                raise ApiError(400, f"seats[{i}].seat must be 'human' or 'ai'.")
            party.append({"seat_id": sid, "prefab_id": s["prefab_id"], "seat": s["seat"]})
        if not any(p["seat"] == "human" for p in party):
            raise ApiError(400, "At least one seat must be human.")
        with self.lock:
            if self.state is not None:
                raise ApiError(409, "This session has already started.")
            try:
                state = self.engine.new_session(copy.deepcopy(self.module), party, self.seed)
            except ValueError as exc:
                raise ApiError(400, scrub_error(exc, self._forbidden)) from None
            if not self.dm_stub and hasattr(self.engine, "emit_dm_hook"):
                self.director = _director.new_director(state)
            self.state, more, ai = self._settle(state)
            self._narrate(state)  # the opening, as it was before any AI seat acted
            self._narrate(self.state, more)
            self._seal_jobs()
            humans = self._human_ids()
            for v in humans:
                self._tell(v, hooks_for_viewer(state.get("hooks") or [], v))  # the opening
            self._tell_deltas(more)
            return {"ok": True, "seats": self._seats(), "viewers": humans, "ai_steps": int(ai.get("steps") or 0)}

    def view(self, viewer: Any) -> dict[str, Any]:
        with self.lock:
            v = self._need_viewer(viewer)
            pv = self.engine.player_view(self.state, v)
            told = self._chronicles.get(v)
            narration = copy.deepcopy(told.lines) if told else []
            rev = None if self.live is None else told.rev if isinstance(told, LiveChronicle) else 0
            return {
                "view": pv,
                "controls": self._controls(v, pv),
                "viewers": self._human_ids(),
                "narration": narration,
                "told_event_id": self._tell(v, pv.get("hooks")),
                "narration_rev": rev,  # null unless the narrator is llm; the client polls only for a number
                **self._director_fields(v),
            }

    def table(self) -> dict[str, Any]:
        with self.lock:
            if self.state is None:
                raise ApiError(409, "No session yet. Start one from the lobby.")
            tv = self.engine.table_view(self.state)
            return {"table": tv, "viewers": self._human_ids()}

    @_then_flush
    def intent(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if set(body) != {"viewer", "intent"}:
            raise ApiError(400, "intent takes exactly {viewer, intent}.")
        with self.lock:
            viewer = self._need_viewer(body["viewer"])
            mode = str(self.state.get("mode"))  # type: ignore[union-attr]
            if mode == "ended":
                raise ApiError(409, "The session has ended.")
            self._need_unpaused()
            intent = validate_intent(body["intent"], viewer, mode)
            res = self.engine.step(self.state, intent)
            if res.get("status") != "ok":
                out: dict[str, Any] = {"ok": False, "error": scrub_error(res.get("error"), self._forbidden)}
                rej = res.get("rejection")
                if isinstance(rej, dict):
                    rej = {k: rej[k] for k in _REJECTION_KEYS if k in rej}
                    known = {o.get("id") for o in (self.engine.player_view(self.state, viewer).get("map") or {}).get("objects") or []}
                    if rej.get("object_id") not in known:
                        # objects.py answers not_visible for a real object out of sight and
                        # unknown_object for a missing one. For an object this viewer has never
                        # seen that difference would confirm it exists, so both read the same.
                        rej.update(object_id="", reason="unknown_object", detail=UNKNOWN_OBJECT_DETAIL)
                        out["error"] = UNKNOWN_OBJECT_DETAIL
                    out["rejection"] = rej
                return 422, out
            self.state, more, ai = self._settle(res["state"])
            return 200, self._reply(viewer, [res, *more], ai)

    @_then_flush
    def decision(self, body: dict[str, Any]) -> dict[str, Any]:
        """One human seat's crisis answer, or give-up. Only `_settle` may then step the engine."""
        if set(body) != {"viewer", "decision_id", "option"}:
            raise ApiError(400, "decision takes exactly {viewer, decision_id, option}.")
        with self.lock:
            viewer = self._need_viewer(body["viewer"])
            if self.director is None:
                raise ApiError(404, "Not found.")
            try:
                dm = _director.decide(self.director, self.state, viewer, body["decision_id"], body["option"])  # type: ignore[arg-type]
            except _director.DecisionError as exc:
                raise ApiError(exc.status, str(exc)) from None
            self.director, self.state, results, ai = _director.settle(dm, self.state, self.engine, self.ai_max_steps)  # type: ignore[arg-type]
            return self._reply(viewer, results, ai)

    def _reply(self, viewer: str, results: list[dict[str, Any]], ai: dict[str, Any]) -> dict[str, Any]:
        """Everything `viewer` may receive for these committed steps. Call it once per commit:
        it also adds the steps to every human seat's Chronicle (#238)."""
        narration = self._narrate(self.state, results).get(viewer, [])  # type: ignore[arg-type]
        self._seal_jobs()
        pv = self.engine.player_view(self.state, viewer)
        seen = self._seen_ids(pv)
        deltas, hooks, events = [], [], []
        for r in results:
            d = (r.get("deltas") or {}).get(viewer)
            if d:
                deltas.append(copy.deepcopy(d))
            hooks.extend(hooks_for_viewer(r.get("hooks") or [], viewer))
            events.extend(events_for_viewer(r.get("events") or [], seen))
        self._tell_deltas(results)
        shown = [e for e in events if e["actor_id"] is not None and e["type"] != "dm_hook"]
        return {
            "ok": True,
            "error": None,
            "event_id": pv.get("event_id"),
            "told_event_id": self._tell(viewer, hooks, shown),
            "mode": pv.get("mode"),
            "room_id": pv.get("room_id"),
            "deltas": deltas,
            "hooks": hooks,
            "events": events,
            "narration": narration,
            "party": pv.get("party"),
            "open_choice": pv.get("open_choice"),
            "active_actor_id": self._active(pv),
            "controls": self._controls(viewer, pv),
            "ai_steps": int(ai.get("steps") or 0),
            "ai_stopped": str(ai.get("stopped") or "")[:32],
            **self._director_fields(viewer),
        }

    def say(self, body: dict[str, Any]) -> dict[str, Any]:
        """Free text -> a proposal from this viewer's own view. Read-only: nothing is
        stepped or emitted. The proposal may be stale by the time the player confirms it
        through `intent`, and the engine's check there is the one that counts."""
        if set(body) != {"viewer", "text"}:
            raise ApiError(400, "say takes exactly {viewer, text}.")
        text = body["text"]
        if not isinstance(text, str) or len(text) > SAY_TEXT_MAX:
            raise ApiError(400, f"'text' must be a string of at most {SAY_TEXT_MAX} characters.")
        with self.lock:
            viewer = self._need_viewer(body["viewer"])
            if self.state.get("mode") == "ended":  # type: ignore[union-attr]
                raise ApiError(409, "The session has ended.")
            self._need_unpaused()
            pv = self.engine.player_view(self.state, viewer)
        proposal = map_text(pv, text)
        if proposal["status"] == "matched":
            try:
                proposal["intent"] = validate_intent(proposal["intent"], viewer, str(pv.get("mode")))
            except ApiError:
                proposal = {"status": "unclear", "message": ASK_AGAIN}
        return {"ok": True, "event_id": pv.get("event_id"), "proposal": proposal}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


class _DMHandler(_Handler):
    """The tabletop handler with DM routes. `_dispatch` (origin, token, static allowlist)
    is inherited unchanged."""

    server: "DMServer"  # type: ignore[assignment]

    def _api(self, method: str, path: str, query: dict[str, list[str]]) -> None:
        game = self.server.game
        if method in ("GET", "HEAD") and path in _DM_GET_PATHS:
            allowed = {"viewer"} if path == "/api/dm/view" else set()
            if set(query) - allowed or any(len(v) != 1 for v in query.values()):
                raise ApiError(400, "Unknown or repeated query parameter.")
            if path == "/api/dm/lobby":
                self._json(200, game.lobby())
            elif path == "/api/dm/view":
                if "viewer" not in query:
                    raise ApiError(400, "Use /api/dm/view?viewer=<seat id>.")
                self._json(200, game.view(query["viewer"][0]))
            else:
                self._json(200, game.table())
            return
        if path == "/api/dm/decision" and game.dm_stub:  # no such route with the stub on
            raise ApiError(404, "Not found.")
        if path in _DM_GET_PATHS or path in _DM_POST_PATHS:
            if method != "POST" or path in _DM_GET_PATHS:
                raise ApiError(405, "Method not allowed.")
        else:
            raise ApiError(404, "Not found.")
        body = self._read_json(DM_MAX_BODY_BYTES)
        if path == "/api/dm/start":
            self._json(200, game.start(body))
            return
        if path == "/api/dm/decision":
            self._json(200, game.decision(body))
            return
        if path == "/api/dm/say":
            self._json(200, game.say(body))
            return
        status, payload = game.intent(body)
        self._json(status, payload)


_DM_GET_PATHS = {"/api/dm/lobby", "/api/dm/view", "/api/dm/table"}
_DM_POST_PATHS = {"/api/dm/start", "/api/dm/intent", "/api/dm/decision", "/api/dm/say"}


class DMServer(ThreadingHTTPServer):
    """127.0.0.1 only, bearer token, same Host / Origin allowlists as `TabletopServer`."""

    daemon_threads = True
    allow_reuse_address = False
    gateway = False  # DM mode is local only; the inherited handler reads this

    def __init__(self, game: DMGame, *, host: str = BIND_HOST, port: int = 0, token: str | None = None) -> None:
        if host != BIND_HOST:
            raise ValueError(f"srd-web only binds {BIND_HOST}; refusing host {host!r}.")
        self.game = game
        self.token = token or secrets.token_urlsafe(32)
        self.static = load_dm_static_files()
        super().__init__((BIND_HOST, int(port)), _DMHandler)
        if self.server_address[0] != BIND_HOST:  # pragma: no cover - defensive
            raise RuntimeError("srd-web bound to an unexpected address.")
        self.port = int(self.server_address[1])
        self.allowed_hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        self.allowed_origins = {f"http://{h}" for h in self.allowed_hosts}

    def server_close(self) -> None:
        self.game.close()  # never waits for a model call
        super().server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/#token={self.token}"


def main_dm(args: argparse.Namespace) -> int:
    """`bin/srd-web --dm-module <path|fixture>`: called from `web_server.main`."""
    from srd2024.runtime.rules_bridge import load_rules_store

    try:
        if args.host != BIND_HOST:
            raise ValueError(f"srd-web only binds {BIND_HOST}; refusing --host {args.host!r}.")
        if getattr(args, "gateway", False):
            raise ValueError("--dm-module is local only; it does not run behind --gateway.")
        narrator = getattr(args, "narrator", None) or "offline"
        options = {
            "spec": getattr(args, "narrator_model", None),
            "timeout_s": getattr(args, "narrator_timeout_s", None),
            "budget_usd": getattr(args, "narrator_budget_usd", None),
            "scene_context": getattr(args, "scene_context", None),
        }
        if getattr(args, "api_base", None) is not None or getattr(args, "api_key_env", None) is not None:
            raise NarratorConfigError("AI DM mode uses only Google's endpoint and $GEMINI_API_KEY; --api-base, --api-key and --api-key-env are refused.")
        config: dict[str, Any] = {}
        if narrator == "llm":
            config = check_config(**options)
            check_key()
        elif any(v is not None for v in options.values()):
            raise NarratorConfigError("--narrator-model, --narrator-timeout-s, --narrator-budget-usd and --scene-context need --narrator llm.")
        module = load_dm_module(args.dm_module)
        rules = load_rules_store(args.rules)
        live = LiveNarrator(module, **config) if narrator == "llm" else None
        game = DMGame(
            module,
            engine_factory=lambda: ExplorationEngine(rules),
            seed=int(args.seed),
            dm_stub=not getattr(args, "director", False),  # --director (#246); the stub is the default
            narrator=narrator,
            live=live,
        )
        server = DMServer(game, port=int(args.port))
    except (ValueError, FileNotFoundError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(f"srd-web: AI DM table for {module.get('title')!s} on 127.0.0.1 only. Open this URL (it carries this launch's token):")
    print(server.url, flush=True)
    print(f"DM layer: {'stub' if game.dm_stub else 'director'}. Press Ctrl-C to stop.", file=sys.stderr, flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


__all__ = [
    "AI_MAX_STEPS",
    "DMGame",
    "DMServer",
    "DM_STATIC_FILES",
    "ExplorationEngine",
    "events_for_viewer",
    "hooks_for_viewer",
    "load_dm_module",
    "main_dm",
    "scrub_error",
    "validate_intent",
]
