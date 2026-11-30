"""Exploration turn loop for AI DM one-shots (#220, WP3), with hand-off to combat `step()`.

The session is one JSON-able dict. `step_exploration(state, intent, rules)` is pure: it
deep-copies the state, applies one intent, and returns the new state with the committed
engine events, hooks and per-viewer visibility deltas. The same intents always produce the
same state, so a session replays from its trace (`replay_exploration`).

Rules of the loop (v1, deliberately simple and deterministic):

- Exploration has no initiative. Turns rotate round-robin through the conscious party in
  seat order, skipping members at 0 HP, dead, or departed. `state["turn"]` counts actor
  turns (it goes up by one every time any actor ends a turn). Each intent ends that
  actor's turn: `move` (up to EXPLORATION_MOVE_FT over engine pathing, closed doors are
  walls), `talk`, `interact`, `scout`, `choose`, `retreat` or `wait`.
- A malformed intent, or one the engine refuses (wrong turn, blocked path, unseen target,
  object rejection, ...), returns `status: "invalid_intent"` with the input state
  unchanged; nothing is committed and the actor may try again.
- `enter_room` encounters fire when a party member's move ENDS inside the encounter room
  (not on line of sight; the party can see goblins through an open door without starting
  the fight). Encounter `talk` and `object` triggers fire on the first talk to that cast
  member and on a successful use of that object.
- Event ids are monotonic per session, one counter shared by exploration, combat and DM
  hook emits. Combat events from `combat.step` are wrapped as EngineEvents with mode
  "combat" and the combat round as `turn`.
- Combat: on `encounter_start` the party (current HP, conditions, slots, resources via the
  dungeon carryover helpers) and the encounter cast become a `start_encounter` intent
  (module bounds and `engine_terrain`, seed = sha256(session seed : encounter id)). While
  `mode == "combat"` intents are forwarded to `combat.step` unchanged; combatants that
  can't act are auto-ended like the arena runner does. When the encounter ends: a party
  win returns to exploration (HP, conditions and resources carried back, defeated enemies
  removed); a party wipe or a `max_rounds` timeout ends the session with the module's
  defeat resolution.
- `retreat` is exploration-only in v1 (seam: `_combat_retreat`).

Hooks carry ids only. DM-only text (room/object/cast story, secret text, resolution text,
the module hook) never appears in a hook payload or a player view.
"""

from __future__ import annotations

import copy
import hashlib
import heapq
import json
import re
from typing import Any

from srd2024.arena.dungeon import build_room_scenario, extract_party_carryover, init_party_carryover
from srd2024.arena.runner import _cannot_act
from srd2024.engine import combat
from srd2024.engine.character import compile_character
from srd2024.engine.combat import distance_ft, movement_path_cost
from srd2024.engine.dice import DeterministicRNG
from srd2024.engine.store import RulesStore, strip_prefix

from . import ai_players
from . import objects as _objects
from .contracts import (
    EXPLORATION_MOVE_FT,
    HOOK_TYPES,
    TALK_TEXT_MAX,
    hook_fact_keys,
    player_object_result,
    screen_exploration_intent,
    tile_id,
)
from .module import engine_terrain, room_cells, room_of, validate_module
from .visibility import VisibilityService

SESSION_SCHEMA = "srd2024.dm.session/1"
TRACE_SCHEMA = "srd2024.dm.trace/1"
EXPLORATION_INTENTS = ("move", "talk", "interact", "scout", "choose", "retreat", "wait")
DEFAULT_MAX_ROUNDS = 10
HOOKS_KEPT = 200  # recent hooks kept in state (player views show the last PLAYER_VIEW_HOOKS)
PLAYER_VIEW_HOOKS = 20
VOLATILE_STATE_KEYS = ("log",)  # excluded from the digest: the log is the input, not the outcome
MAX_COMBAT_AUTO_SKIPS = 64

def _obj_states_map(module: dict[str, Any], obj_state: dict[str, Any]) -> dict[str, str]:
    """`{object id: state}` for engine_terrain and visibility."""
    return dict(_objects.blocking_states(module, obj_state))


def _inventory(obj_state: dict[str, Any], actor_id: str) -> list[str]:
    return list((obj_state.get("items") or {}).get(actor_id) or [])


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


class IntentError(ValueError):
    """An intent the engine refuses. The step returns invalid_intent with state unchanged."""

    def __init__(self, message: str, *, rejection: dict[str, Any] | None = None, dm_detail: str | None = None) -> None:
        super().__init__(message)
        self.rejection = rejection
        self.dm_detail = dm_detail  # DM scope: may name creatures or objects; never shown to a player


NOT_YOUR_TURN = "It isn't your turn."
# Fixed, player-safe reasons for a refused attack on a target the attacker can see (#232).
ATTACK_REFUSALS = {
    "out_of_reach": "Out of reach: move closer first.",
    "out_of_range": "Out of range: move closer first.",
    "no_line_of_sight": "You don't have a clear line to that target.",
}


def _player_combat_error(ctx: "_Ctx", intent: dict[str, Any], error: str) -> str:
    """A player-safe reason for a refused combat intent: no other creature's id or name.
    `error` is the engine's own (DM-scope) reason; it is only compared, never shown."""
    cs = _cstate(ctx.st) or {}
    order = cs.get("turn_order") or []
    if order and intent.get("actor_id") is not None and intent.get("actor_id") != order[int(cs.get("active_index", 0)) % len(order)]:
        return NOT_YOUR_TURN
    if intent.get("type") == "attack":
        # Only for a target this actor sees now, so a guessed id never learns whether it exists.
        actor, target_id = intent.get("actor_id"), intent.get("target_id")
        if isinstance(actor, str) and isinstance(target_id, str) and actor in ctx.party_ids:
            seen = {t["id"] for t in ctx.vis.snapshot(actor)["tokens"] if t.get("side") == "enemy" and t.get("detail") != "marker"}
            why = weapon_refusal(cs, actor, target_id, intent.get("weapon")) if target_id in seen else None
            if why and why[1] == error:  # the actual reason, not just another thing that's true
                return ATTACK_REFUSALS.get(why[0], "The engine refused that combat action.")
    return "The engine refused that combat action."


def weapon_refusal(cs: dict[str, Any], actor_id: str, target_id: str, weapon_slug: Any) -> tuple[str, str] | None:
    """`combat.weapon_target_refusal`, with ("", "") if the weapon can be used on that target, or
    None if either creature or the weapon isn't there. DM scope: the message names the target,
    and the caller checks what a player may know."""
    actor, target = ((cs.get("combatants") or {}).get(c) for c in (actor_id, target_id))
    if not actor or not target or not target.get("alive") or not isinstance(weapon_slug, str):
        return None
    slug = strip_prefix(weapon_slug)
    weapon = next((w for w in actor.get("weapons") or [] if strip_prefix(w.get("slug", "")) == slug), None)
    if weapon is None:
        return None
    return combat.weapon_target_refusal(actor, target, weapon, cs.get("terrain"), target_id) or ("", "")


def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def module_sha256(module: dict[str, Any]) -> str:
    return hashlib.sha256(_canon(module).encode("utf-8")).hexdigest()


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _pos_of(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict) or not _is_int(raw.get("x")) or not _is_int(raw.get("y")):
        raise IntentError("position must be an object with integer x and y")
    x, y = int(raw["x"]), int(raw["y"])
    if x % 5 or y % 5:
        raise IntentError("position must be 5-ft aligned")
    if abs(x) > 10_000 or abs(y) > 10_000:
        raise IntentError("position out of range")
    return {"x": x, "y": y}


def _str_field(intent: dict[str, Any], key: str, max_len: int = 64) -> str:
    v = intent.get(key)
    if not isinstance(v, str) or not v or len(v) > max_len:
        raise IntentError(f"'{key}' must be a non-empty string of at most {max_len} characters")
    return v


def _cond_slugs(conds: Any) -> list[str]:
    out = []
    for c in conds or []:
        slug = strip_prefix(str(c.get("condition") if isinstance(c, dict) else c)).lower()
        if slug and slug not in out:
            out.append(slug)
    return sorted(out)


def _cstate(st: dict[str, Any]) -> dict[str, Any] | None:
    """The live combat state while an encounter runs, else None."""
    cb = st.get("combat") if st.get("mode") == "combat" else None
    return cb.get("state") if isinstance(cb, dict) else None


def _combat_seed(seed: int, encounter_id: str) -> int:
    return int.from_bytes(hashlib.sha256(f"{int(seed)}:{encounter_id}".encode()).digest()[:4], "big")


def _cast_side(side: str) -> str:
    return "enemy" if side == "enemy" else "neutral"


# ---------------------------------------------------------------------------
# Step context
# ---------------------------------------------------------------------------


class _Ctx:
    """Mutable working copy for one step. Built from a deep copy, so the input never changes."""

    def __init__(self, state: dict[str, Any], rules: RulesStore) -> None:
        self.st = state
        self.rules = rules
        self.module = state["module"]
        self.vis = VisibilityService.from_state(self.module, state["visibility"])
        self.events: list[dict[str, Any]] = []
        self.hooks: list[dict[str, Any]] = []
        self.deltas: dict[str, dict[str, Any]] = {}

    # -- lookups ---------------------------------------------------------------
    @property
    def party_ids(self) -> list[str]:
        return [p["id"] for p in self.st["party"]]

    def cast(self, cid: str) -> dict[str, Any] | None:
        return next((c for c in self.module.get("cast") or [] if c["id"] == cid), None)

    def obj_states(self) -> dict[str, str]:
        return _obj_states_map(self.module, self.st["objects"])

    def terrain(self) -> dict[str, Any]:
        return engine_terrain(self.module, self.obj_states())

    def bounds(self) -> dict[str, int]:
        return dict(self.module["map"]["bounds"])

    def conscious(self, pid: str) -> bool:
        if pid in self.st["departed"]:
            return False
        cs = _cstate(self.st)
        if cs is not None:
            c = cs["combatants"].get(pid)
            if c is not None:
                return bool(c.get("alive")) and int(c.get("hp", 0)) > 0
        co = self.st["carryover"][pid]
        return bool(co.get("alive")) and int(co.get("hp", 0)) > 0

    def present_party(self) -> list[str]:
        return [p for p in self.party_ids if p not in self.st["departed"] and self.st["carryover"][p].get("alive")]

    # -- commits ---------------------------------------------------------------
    def event(self, etype: str, actor_id: str | None, data: dict[str, Any], *, mode: str | None = None, turn: int | None = None) -> dict[str, Any]:
        self.st["event_id"] += 1
        ev = {
            "event_id": self.st["event_id"],
            "turn": int(self.st["turn"] if turn is None else turn),
            "mode": mode or self.st["mode"],
            "type": etype,
            "actor_id": actor_id,
            "data": data,
        }
        self.events.append(ev)
        return ev

    def hook(self, hook: str, event_id: int, payload: dict[str, Any], *, scope: str = "party", viewer_ids: list[str] | None = None) -> None:
        h: dict[str, Any] = {"hook": hook, "event_id": int(event_id), "scope": scope, "payload": copy.deepcopy(payload)}
        if scope == "viewer":
            h["viewer_ids"] = list(viewer_ids or [])
        self.hooks.append(h)
        self.st["hooks"].append(copy.deepcopy(h))  # callers may mutate returned hooks; state keeps its own
        if len(self.st["hooks"]) > HOOKS_KEPT:
            del self.st["hooks"][: len(self.st["hooks"]) - HOOKS_KEPT]

    # -- tokens & visibility ---------------------------------------------------
    def tokens(self) -> list[dict[str, Any]]:
        toks: list[dict[str, Any]] = []
        ccombs = (_cstate(self.st) or {}).get("combatants") or {}
        for p in self.st["party"]:
            pid = p["id"]
            if pid in self.st["departed"] or not self.st["carryover"][pid].get("alive"):
                continue
            if pid in ccombs:
                c = ccombs[pid]
                if not c.get("alive"):
                    continue
                toks.append({"id": pid, "pos": dict(c["position"]), "side": "party", "name": p["name"], "hp": int(c["hp"]), "hp_max": int(c["hp_max"]), "conditions": _cond_slugs(c.get("conditions"))})
            else:
                co = self.st["carryover"][pid]
                toks.append({"id": pid, "pos": dict(self.st["positions"][pid]), "side": "party", "name": p["name"], "hp": int(co["hp"]), "hp_max": int(co["hp_max"]), "conditions": _cond_slugs(co.get("conditions"))})
        for cid, cs in sorted(self.st["cast"].items()):
            if cs["removed"]:
                continue
            m = self.cast(cid) or {}
            if cid in ccombs:
                c = ccombs[cid]
                if not c.get("alive") or int(c.get("hp", 0)) <= 0:
                    continue
                toks.append({"id": cid, "pos": dict(c["position"]), "side": _cast_side(m.get("side", "enemy")), "name": m.get("name", cid), "hp": int(c["hp"]), "hp_max": int(c["hp_max"]), "conditions": _cond_slugs(c.get("conditions"))})
            else:
                toks.append({"id": cid, "pos": dict(cs["pos"]), "side": _cast_side(m.get("side", "neutral")), "name": m.get("name", cid), "hp": int(cs["hp"]), "hp_max": int(cs["hp_max"]), "conditions": []})
        return toks

    def update_vis(self) -> None:
        cs = _cstate(self.st)
        turn = cs["round"] if cs is not None else self.st["turn"]
        d = self.vis.update(event_id=self.st["event_id"], turn=int(turn), tokens=self.tokens(), object_states=self.obj_states())
        for vid, delta in d.items():
            self.deltas[vid] = _merge_delta(self.deltas.get(vid), delta)

    def finish(self) -> dict[str, Any]:
        self.st["visibility"] = self.vis.to_state()
        return self.st


def _merge_delta(old: dict[str, Any] | None, new: dict[str, Any]) -> dict[str, Any]:
    """Fold two consecutive deltas for one viewer into one (later facts win)."""
    if old is None:
        return copy.deepcopy(new)
    out = copy.deepcopy(old)
    out["event_id"], out["turn"] = new["event_id"], new["turn"]
    for key in ("newly_visible", "tiles_changed"):  # tiles by id; the later copy wins
        merged = {t["id"]: t for t in out.get(key) or []}
        merged.update({t["id"]: t for t in new.get(key) or []})
        if key in out or key in new:
            out[key] = list(merged.values())
    now_vis = {t["id"] for t in new["newly_visible"]}
    out["newly_remembered"] = [t for t in out["newly_remembered"] if t not in now_vis]
    out["newly_remembered"] += [t for t in new["newly_remembered"] if t not in out["newly_remembered"]]
    gone = set(new["tokens_disappeared"])
    for key in ("tokens_appeared", "tokens_moved"):
        out[key] = [t for t in out[key] if t["id"] not in gone]
    appeared_ids = {t["id"] for t in out["tokens_appeared"]}
    for tv in new["tokens_appeared"]:
        if tv["id"] in out["tokens_disappeared"]:
            out["tokens_disappeared"].remove(tv["id"])
            out["tokens_moved"].append(tv)
        else:
            out["tokens_appeared"].append(tv)
            appeared_ids.add(tv["id"])
    for tv in new["tokens_moved"]:
        lst = out["tokens_appeared"] if tv["id"] in appeared_ids else out["tokens_moved"]
        for i, old_tv in enumerate(lst):
            if old_tv["id"] == tv["id"]:
                lst[i] = tv
                break
        else:
            lst.append(tv)
    out["tokens_disappeared"] += [t for t in new["tokens_disappeared"] if t not in out["tokens_disappeared"] and t not in appeared_ids]
    obj_app = {o["id"] for o in out["objects_appeared"]}
    for ov in new["objects_appeared"]:
        if ov["id"] not in obj_app:
            out["objects_appeared"].append(ov)
    for ov in new["objects_changed"]:
        lst = out["objects_appeared"] if ov["id"] in obj_app else out["objects_changed"]
        for i, o in enumerate(lst):
            if o["id"] == ov["id"]:
                lst[i] = ov
                break
        else:
            lst.append(ov)
    return out


# ---------------------------------------------------------------------------
# Session setup
# ---------------------------------------------------------------------------


def new_session(module: dict[str, Any], party: list[dict[str, Any]], seed: int, rules: RulesStore) -> dict[str, Any]:
    """Start a session in the module's start room. Raises ValueError on a bad module or party.

    `party` is `[{"seat_id", "prefab_id", "seat": "human"|"ai", "policy"?: "heuristic"}]`.
    Seat ids become the party's actor and combatant ids.
    """
    problems = validate_module(module)
    if problems:
        raise ValueError("invalid module: " + "; ".join(problems[:5]))
    if not _is_int(seed):
        raise ValueError("seed must be an integer")
    mod = copy.deepcopy(module)
    settings = mod.setdefault("settings", {})
    settings.setdefault("shared_memory", True)
    settings.setdefault("sight_range_ft", 120)
    settings.setdefault("max_party", 4)
    settings.setdefault("min_party", 1)
    if not isinstance(party, list) or not (settings["min_party"] <= len(party) <= settings["max_party"]):
        raise ValueError(f"party must list {settings['min_party']}..{settings['max_party']} seats")
    prefabs = {p["id"]: p for p in mod["prefabs"]}
    cast_ids = {c["id"] for c in mod.get("cast") or []}
    seats: list[dict[str, Any]] = []
    compiled: list[dict[str, Any]] = []
    statblocks: dict[str, Any] = {}
    for i, entry in enumerate(party):
        if not isinstance(entry, dict):
            raise ValueError(f"party[{i}] must be an object")
        sid = entry.get("seat_id")
        if not isinstance(sid, str) or not sid or len(sid) > 64 or not all(ch.isalnum() or ch in "-_" for ch in sid):
            raise ValueError(f"party[{i}].seat_id must be a short slug")
        if sid in statblocks or sid in cast_ids:
            raise ValueError(f"party[{i}].seat_id {sid!r} is duplicated or clashes with a cast id")
        pf = prefabs.get(entry.get("prefab_id"))
        if pf is None:
            raise ValueError(f"party[{i}].prefab_id {entry.get('prefab_id')!r} is not a module prefab")
        seat = entry.get("seat", "human")
        if seat not in ("human", "ai"):
            raise ValueError(f"party[{i}].seat must be 'human' or 'ai'")
        policy = None
        if seat == "ai":
            policy = ai_players.validate_policy(entry.get("policy", ai_players.DEFAULT_POLICY))
        res = compile_character(pf["spec"], rules)
        if not res.get("valid"):
            raise ValueError(f"prefab {pf['id']!r} does not compile: {res.get('errors')}")
        sb = copy.deepcopy(res["statblock"])
        statblocks[sid] = sb
        compiled.append({"id": sid, "name": pf["name"], "statblock": sb})
        seats.append({"id": sid, "prefab_id": pf["id"], "name": pf["name"], "seat": seat, "policy": policy})

    carry = init_party_carryover(compiled, rules)
    spots = mod["start"]["positions"]
    positions = {s["id"]: {"x": int(spots[i]["x"]), "y": int(spots[i]["y"])} for i, s in enumerate(seats)}
    obj_state = _objects.initial_object_state(mod)
    for s in seats:
        items = prefabs[s["prefab_id"]].get("items") or []
        if items:
            obj_state = _objects.give_starting_items(obj_state, s["id"], list(items))
    cast_state = {}
    for c in mod.get("cast") or []:
        rec = rules.get_monster(strip_prefix(c["monster"])) or {}
        hp = int(rec.get("hp_max") or rec.get("hp") or 1)
        cast_state[c["id"]] = {"pos": {"x": int(c["pos"]["x"]), "y": int(c["pos"]["y"])}, "hp": hp, "hp_max": hp, "removed": False, "talked": False}
    vis = VisibilityService(mod, [s["id"] for s in seats])
    state: dict[str, Any] = {
        "schema": SESSION_SCHEMA,
        "module_id": mod["id"],
        "module_sha256": module_sha256(module),
        "module": mod,
        "seed": int(seed),
        "rng": DeterministicRNG(seed=int(seed)).to_dict(),
        "mode": "exploration",
        "event_id": 0,
        "turn": 1,
        "active_index": 0,
        "party": seats,
        "statblocks": statblocks,
        "carryover": carry,
        "positions": positions,
        "departed": [],
        "cast": cast_state,
        "objects": obj_state,
        "rooms_visited": [],
        "secrets": {},
        "encounters": {e["id"]: "pending" for e in mod.get("encounters") or []},
        "choices": {},
        "open_choice": None,
        "resolution": None,
        "combat": None,
        "hooks": [],
        "dm_hooks": [],
        "visibility": vis.to_state(),
        "log": [],
    }
    ctx = _Ctx(state, rules)
    ev = ctx.event("session_started", None, {"module_id": mod["id"], "party_ids": ctx.party_ids, "room_id": mod["start"]["room"]})
    ctx.update_vis()
    _party_status(ctx, ev["event_id"])
    _room_entries(ctx, ev["event_id"], ctx.party_ids, how="start")
    return ctx.finish()


# ---------------------------------------------------------------------------
# Hooks helpers
# ---------------------------------------------------------------------------


def _party_members(ctx: _Ctx) -> list[dict[str, Any]]:
    out = []
    ccombs = (_cstate(ctx.st) or {}).get("combatants") or {}
    for p in ctx.st["party"]:
        pid = p["id"]
        co = ctx.st["carryover"][pid]
        src = ccombs.get(pid)
        if src is not None:
            hp, hp_max, thp, alive, conds = int(src["hp"]), int(src["hp_max"]), int(src.get("temp_hp", 0)), bool(src.get("alive")), _cond_slugs(src.get("conditions"))
        else:
            hp, hp_max, thp, alive, conds = int(co["hp"]), int(co["hp_max"]), int(co.get("temp_hp", 0)), bool(co.get("alive")), _cond_slugs(co.get("conditions"))
        out.append({"id": pid, "name": p["name"], "hp": hp, "hp_max": hp_max, "temp_hp": thp, "conditions": conds, "down": alive and hp <= 0, "dead": not alive, "seat": p["seat"]})
    return out


def _party_status(ctx: _Ctx, event_id: int) -> None:
    lead = next((p for p in ctx.present_party()), None)
    room = room_of(ctx.module, ctx.st["positions"][lead]) if lead else None
    ctx.hook("party_status", event_id, {"members": _party_members(ctx), "mode": ctx.st["mode"], "room_id": room})


def _visible_in_room(ctx: _Ctx, viewer_ids: list[str], room_id: str) -> tuple[list[str], list[str], list[str]]:
    room = next(r for r in ctx.module["rooms"] if r["id"] == room_id)
    cells = {f"{x},{y}" for x, y in room_cells(room)}
    tiles: set[str] = set()
    for v in viewer_ids:
        tiles |= set(ctx.vis.visible_tile_ids(v)) & cells
    objs = sorted(
        o["id"] for o in ctx.module.get("objects") or [] if not o.get("hidden") and tile_id(o["pos"]) in tiles
    )
    cast = sorted(
        cid for cid, cs in ctx.st["cast"].items() if not cs["removed"] and tile_id(_cast_pos(ctx, cid)) in tiles
    )
    return sorted(tiles, key=lambda t: tuple(int(v) for v in t.split(","))), objs, cast


def _cast_pos(ctx: _Ctx, cid: str) -> dict[str, int]:
    cs = _cstate(ctx.st)
    if cs is not None and cid in cs["combatants"]:
        return dict(cs["combatants"][cid]["position"])
    return dict(ctx.st["cast"][cid]["pos"])


def _room_entries(ctx: _Ctx, event_id: int, actor_ids: list[str], *, how: str) -> None:
    """scene_enter on first entry, enter_room secret fallbacks, then enter_room encounters.

    The engine never emits choice_prompt (MF6): the DM layer does, through emit_dm_hook."""
    by_room: dict[str, list[str]] = {}
    for pid in actor_ids:
        if pid in ctx.st["departed"]:
            continue
        rid = room_of(ctx.module, ctx.st["positions"][pid])
        if rid is not None and rid not in ctx.st["rooms_visited"]:
            by_room.setdefault(rid, []).append(pid)
    for rid in sorted(by_room, key=lambda r: [x["id"] for x in ctx.module["rooms"]].index(r)):
        who = by_room[rid]
        ctx.st["rooms_visited"].append(rid)
        tiles, objs, cast = _visible_in_room(ctx, who, rid)
        room = next(r for r in ctx.module["rooms"] if r["id"] == rid)
        ctx.hook(
            "scene_enter",
            event_id,
            {"room_id": rid, "room_name": room["name"], "entered_by": who, "how": how, "visible_tile_ids": tiles, "visible_object_ids": objs, "visible_cast_ids": cast, "first_visit": True},
        )
    rooms_now = {room_of(ctx.module, ctx.st["positions"][p]) for p in actor_ids if p not in ctx.st["departed"]}
    for sec in ctx.module.get("secrets") or []:
        fb = sec.get("fallback") or {}
        if fb.get("trigger") == "enter_room" and fb.get("room") in rooms_now:
            _reveal_secrets(ctx, event_id, [sec["id"]], actor_ids[0], "scene", fb["room"])
    if ctx.st["mode"] != "exploration":
        return
    for enc in ctx.module.get("encounters") or []:
        if ctx.st["encounters"].get(enc["id"]) != "pending":
            continue
        trig = enc.get("trigger") or {}
        if trig.get("type") != "enter_room":
            continue
        rid = trig.get("room", enc.get("room"))
        if any(room_of(ctx.module, ctx.st["positions"][p]) == rid for p in actor_ids if p not in ctx.st["departed"]):
            _start_combat(ctx, enc, "enter_room")
            return


def _choice_payload(ch: dict[str, Any]) -> dict[str, Any]:
    return {
        "choice_id": ch["id"],
        "prompt": ch["prompt"],
        "options": [{"id": o["id"], "label": o["label"]} for o in ch["options"]],
        "for_actor_ids": list(ch.get("for_actor_ids") or []),
    }


def choice_prompt_emit(module: dict[str, Any], choice_id: str, *, scope: str = "party") -> dict[str, Any]:
    """The `DMHookEmit` a DM layer sends to open a module choice (prompt and options as written)."""
    ch = next(c for c in module["choices"] if c["id"] == choice_id)
    return {"hook": "choice_prompt", "scope": scope, "payload": _choice_payload(ch)}


def _ending(ctx: _Ctx, key: str) -> str:
    """`module["endings"][key]` (MF4): on_retreat or on_defeat."""
    return str(ctx.module["endings"][key])


def _end_session(ctx: _Ctx, resolution_id: str | None, outcome: str, facts: dict[str, Any]) -> None:
    prev = ctx.st["mode"]
    ctx.st["mode"] = "ended"
    ctx.st["resolution"] = {"resolution_id": resolution_id, "outcome": outcome}
    ev = ctx.event("mode_changed", None, {"from": prev, "to": "ended"}, mode="ended")
    ctx.hook("resolution", ev["event_id"], {"resolution_id": resolution_id or outcome, "outcome": outcome, "summary_facts": facts})
    _party_status(ctx, ev["event_id"])


def _reveal_secrets(ctx: _Ctx, event_id: int, secret_ids: list[str], actor_id: str, source: str, source_id: str | None) -> list[str]:
    fired = []
    shared = bool(ctx.module["settings"].get("shared_memory", True))
    for sid in secret_ids:
        if sid in ctx.st["secrets"]:
            continue
        who = ctx.present_party() if shared else [actor_id]
        ctx.st["secrets"][sid] = {"revealed_to": who, "event_id": event_id}
        fired.append(sid)
        payload = {"secret_id": sid, "revealed_to": who, "source": source, "source_id": source_id}
        if shared:
            ctx.hook("secret_revealed", event_id, payload)
        else:
            ctx.hook("secret_revealed", event_id, payload, scope="viewer", viewer_ids=who)
    return fired


# ---------------------------------------------------------------------------
# Combat hand-off
# ---------------------------------------------------------------------------


def _wrap_combat_events(ctx: _Ctx, res: dict[str, Any], actor_id: str | None) -> None:
    rnd = int(ctx.st["combat"]["state"]["round"]) if ctx.st.get("combat") else 0
    for ev in res.get("events") or []:
        ctx.event(str(ev.get("type")), ev.get("actor_id") or ev.get("combatant_id") or actor_id, copy.deepcopy(ev), mode="combat", turn=rnd)


def build_start_encounter(state: dict[str, Any], encounter_id: str) -> dict[str, Any]:
    """The `start_encounter` intent the engine hands to `combat.step` for this encounter."""
    mod = state["module"]
    enc = next(e for e in mod["encounters"] if e["id"] == encounter_id)
    pids = [p["id"] for p in state["party"] if p["id"] not in state["departed"] and state["carryover"][p["id"]].get("alive")]
    compiled = {
        "id": mod["id"],
        "name": mod["title"],
        "tier": 1,
        "party_level": max(1, min(int(state["statblocks"][p].get("level", 1)) for p in pids)) if pids else 1,
        "party": [{"id": p, "name": next(s["name"] for s in state["party"] if s["id"] == p), "statblock": state["statblocks"][p]} for p in pids],
        "rooms": [
            {
                "id": enc["room"],
                "name": enc["room"],
                "party_spawns": {p: dict(state["positions"][p]) for p in pids},
                "enemies": [
                    {"id": cid, "monster": c["monster"], "name": c["name"], "side": "enemy", "position": dict(state["cast"][cid]["pos"])}
                    for cid in enc["cast_ids"]
                    for c in mod["cast"]
                    if c["id"] == cid and not state["cast"][cid]["removed"]
                ],
                "max_rounds": int(enc.get("max_rounds", DEFAULT_MAX_ROUNDS)),
            }
        ],
    }
    scen = build_room_scenario(compiled, 0, {p: state["carryover"][p] for p in pids})
    return {
        "type": "start_encounter",
        "encounter_id": encounter_id,
        "seed": _combat_seed(state["seed"], encounter_id),
        "combatants": scen["combatants"],
        "bounds": dict(mod["map"]["bounds"]),
        "terrain": engine_terrain(mod, _obj_states_map(state["module"], state["objects"])),
    }


def _start_combat(ctx: _Ctx, enc: dict[str, Any], trigger: str) -> None:
    start = build_start_encounter(ctx.st, enc["id"])
    res = combat.step(None, start, ctx.rules)
    if res.get("status") != "ok":
        raise IntentError("The engine couldn't start that encounter.", dm_detail=str(res.get("error")))
    ctx.st["encounters"][enc["id"]] = "active"
    ctx.st["mode"] = "combat"
    ctx.st["combat"] = {
        "encounter_id": enc["id"],
        "room_id": enc["room"],
        "max_rounds": int(enc.get("max_rounds", DEFAULT_MAX_ROUNDS)),
        "party_ids": [c["id"] for c in start["combatants"] if c.get("side") == "party"],
        "enemy_ids": [c["id"] for c in start["combatants"] if c.get("side") != "party"],
        "state": res["state"],
    }
    ev = ctx.event("mode_changed", None, {"from": "exploration", "to": "combat", "encounter_id": enc["id"], "trigger": trigger}, mode="combat", turn=1)
    visible_enemies = [e for e in ctx.st["combat"]["enemy_ids"] if ctx.vis.party_can_see(ctx.st["cast"][e]["pos"])]
    ctx.hook(
        "encounter_start",
        ev["event_id"],
        {"encounter_id": enc["id"], "room_id": enc["room"], "trigger": trigger, "party_ids": ctx.st["combat"]["party_ids"], "enemy_ids": visible_enemies},
    )
    _wrap_combat_events(ctx, res, None)
    _party_status(ctx, ev["event_id"])
    _combat_settle(ctx)


def _combat_over(cb: dict[str, Any]) -> str | None:
    """"party", "enemy" or "timeout" once the fight is over, else None.

    Only the engine ends an encounter: its status must be "ended", and the winner comes from
    its own `encounter_ended.winner_side`. A party that is all at 0 HP but still rolling death
    saves is NOT over (the engine counts dying PCs as standing). The `max_rounds` timeout is
    ours and goes to `endings.on_defeat`.
    """
    cstate = cb["state"]
    if cstate.get("status") == "ended":
        return "party" if cb.get("winner_side") == "party" else "enemy"
    if int(cstate.get("round", 1)) > int(cb["max_rounds"]):
        return "timeout"
    return None


def _combat_settle(ctx: _Ctx) -> None:
    """Auto-end turns of combatants that can't act, then close the encounter if it is over."""
    cb = ctx.st["combat"]
    for _ in range(MAX_COMBAT_AUTO_SKIPS):
        if _combat_over(cb):
            break
        cs = cb["state"]
        active = cs["turn_order"][int(cs["active_index"]) % len(cs["turn_order"])]
        if not _cannot_act(cs["combatants"][active], ctx.rules):
            break
        _apply_combat_step(ctx, {"type": "end_turn", "actor_id": active}, auto=True)
    outcome = _combat_over(cb)
    if outcome:
        _end_combat(ctx, outcome)


def _apply_combat_step(ctx: _Ctx, intent: dict[str, Any], *, auto: bool = False) -> None:
    cb = ctx.st["combat"]
    before = cb["state"]
    res = combat.step(before, intent, ctx.rules)
    if res.get("status") != "ok":
        error = str(res.get("error") or "")
        raise IntentError(_player_combat_error(ctx, intent, error), dm_detail=error)
    cb["state"] = res["state"]
    for cev in res.get("events") or []:
        if cev.get("type") == "encounter_ended":
            cb["winner_side"] = cev.get("winner_side")
    _wrap_combat_events(ctx, res, intent.get("actor_id"))
    diff = res.get("state_diff") or {}
    party = set(cb["party_ids"])
    party_hit = any(ch.get("id") in party for ch in (diff.get("hp_changes") or []) + (diff.get("condition_changes") or []))
    for cid, c in cb["state"]["combatants"].items():
        if cid in party:
            ctx.st["positions"][cid] = dict(c["position"])
        elif cid in ctx.st["cast"]:
            ctx.st["cast"][cid]["pos"] = dict(c["position"])
            ctx.st["cast"][cid]["hp"] = max(0, int(c["hp"]))
    if diff.get("position_changes") or diff.get("hp_changes") or diff.get("condition_changes"):
        ctx.update_vis()
    if party_hit:
        _party_status(ctx, ctx.st["event_id"])


def _end_combat(ctx: _Ctx, outcome: str) -> None:
    cb = ctx.st["combat"]
    final = cb["state"]
    won = outcome == "party"
    ctx.st["carryover"] = extract_party_carryover(final, ctx.st["carryover"], room_won=won)
    for cid in cb["enemy_ids"]:
        c = final["combatants"][cid]
        cs = ctx.st["cast"][cid]
        cs["pos"], cs["hp"] = dict(c["position"]), max(0, int(c["hp"]))
        if not c.get("alive") or int(c["hp"]) <= 0:
            cs["removed"] = True
    for pid in cb["party_ids"]:
        ctx.st["positions"][pid] = dict(final["combatants"][pid]["position"])
    ctx.st["encounters"][cb["encounter_id"]] = "won" if won else ("timeout" if outcome == "timeout" else "lost")
    enc_id = cb["encounter_id"]
    ctx.st["combat"] = {"encounter_id": enc_id, "last_state": final, "outcome": outcome}
    if won:
        ctx.st["mode"] = "exploration"
        ev = ctx.event("mode_changed", None, {"from": "combat", "to": "exploration", "encounter_id": enc_id, "outcome": outcome}, mode="exploration")
        ctx.st["combat"] = None
        ctx.update_vis()
        _party_status(ctx, ev["event_id"])
        enc = next(e for e in ctx.module["encounters"] if e["id"] == enc_id)
        if enc.get("on_victory"):
            res = next(r for r in ctx.module["resolutions"] if r["id"] == enc["on_victory"])
            _end_session(ctx, res["id"], res["outcome"], {"encounter_id": enc_id})
            return
        _fix_active(ctx)
        _room_entries(ctx, ev["event_id"], ctx.party_ids, how="enter")
        return
    ctx.st["combat"] = None
    ctx.update_vis()
    _end_session(ctx, _ending(ctx, "on_defeat"), "defeat", {"encounter_id": enc_id, "reason": "max_rounds" if outcome == "timeout" else "party_down"})


def _combat_retreat(ctx: _Ctx, intent: dict[str, Any]) -> None:
    """Seam for retreating out of a fight (DM swarm, after I1). v1 refuses it."""
    raise IntentError("retreat during combat is not supported in v1")


# ---------------------------------------------------------------------------
# Exploration actions
# ---------------------------------------------------------------------------


def active_actor(state: dict[str, Any]) -> str | None:
    """Who acts now: the exploration seat, or the active combatant in combat; None when ended."""
    if state.get("mode") == "combat":
        cs = state["combat"]["state"]
        return cs["turn_order"][int(cs["active_index"]) % len(cs["turn_order"])]
    if state.get("mode") != "exploration":
        return None
    order = [p["id"] for p in state["party"]]
    return order[int(state["active_index"]) % len(order)]


def _fix_active(ctx: _Ctx) -> None:
    """Move active_index forward (inclusive) to the next conscious, present member."""
    order = ctx.party_ids
    for k in range(len(order)):
        idx = (int(ctx.st["active_index"]) + k) % len(order)
        if ctx.conscious(order[idx]):
            ctx.st["active_index"] = idx
            return


def _advance(ctx: _Ctx) -> None:
    ctx.st["turn"] += 1
    ctx.st["active_index"] = (int(ctx.st["active_index"]) + 1) % len(ctx.party_ids)
    _fix_active(ctx)


def _occupied(ctx: _Ctx, pos: dict[str, int], except_id: str) -> bool:
    for t in ctx.tokens():
        if t["id"] != except_id and tile_id(t["pos"]) == tile_id(pos):
            return True
    return False


def _path_cost(ctx: _Ctx, start: dict[str, int], dest: dict[str, int]) -> int:
    b = ctx.bounds()
    if not (b["min_x"] <= dest["x"] <= b["max_x"] and b["min_y"] <= dest["y"] <= b["max_y"]):
        raise IntentError("destination is outside the map")
    cost, err = movement_path_cost(start, dest, b, ctx.terrain(), max_cost=EXPLORATION_MOVE_FT)
    if cost is None:
        raise IntentError(err or "no path")
    if cost > EXPLORATION_MOVE_FT:
        raise IntentError(f"destination is {cost} ft away; the limit is {EXPLORATION_MOVE_FT} ft per turn")
    return int(cost)


def _do_move(ctx: _Ctx, actor: str, intent: dict[str, Any]) -> None:
    dest = _pos_of(intent.get("to"))
    start = dict(ctx.st["positions"][actor])
    if dest == start:
        raise IntentError("destination is the current position")
    if _occupied(ctx, dest, actor):
        raise IntentError("destination is occupied")
    cost = _path_cost(ctx, start, dest)
    ctx.st["positions"][actor] = dest
    _advance(ctx)
    ev = ctx.event("moved", actor, {"from": start, "to": dest, "cost_ft": cost})
    ctx.update_vis()
    _room_entries(ctx, ev["event_id"], [actor], how="enter")


def _do_talk(ctx: _Ctx, actor: str, intent: dict[str, Any]) -> None:
    cid = _str_field(intent, "target_id")
    text = intent.get("text")
    if not isinstance(text, str):
        raise IntentError("'text' must be a string")
    if len(text) > TALK_TEXT_MAX:
        raise IntentError(f"'text' is longer than {TALK_TEXT_MAX} characters")
    cs = ctx.st["cast"].get(cid)
    cm = ctx.cast(cid)
    if cs is None or cm is None or cs["removed"] or not ctx.vis.can_see(actor, cs["pos"]):
        raise IntentError("you can't see anyone like that to talk to")
    room = room_of(ctx.module, ctx.st["positions"][actor])
    if room is None or room != room_of(ctx.module, cs["pos"]):
        raise IntentError("you must be in the same room to talk")
    first = not cs["talked"]
    cs["talked"] = True
    _advance(ctx)
    ev = ctx.event("talked", actor, {"target_id": cid, "text": text, "first": first})
    if first and cm.get("talk_reveals"):
        _reveal_secrets(ctx, ev["event_id"], list(cm["talk_reveals"]), actor, "talk", cid)
    if first:
        for enc in ctx.module.get("encounters") or []:
            trig = enc.get("trigger") or {}
            if ctx.st["encounters"].get(enc["id"]) == "pending" and trig.get("type") == "talk" and trig.get("cast_id") == cid:
                _start_combat(ctx, enc, "talk")
                return


def _do_interact(ctx: _Ctx, actor: str, intent: dict[str, Any]) -> None:
    oi = intent.get("object")
    if not isinstance(oi, dict):
        raise IntentError("'object' must be an ObjectIntent object")
    obj_id = _str_field(oi, "object_id")
    action = _str_field(oi, "action", 32)
    if oi.get("actor_id", actor) != actor:
        raise IntentError("object.actor_id must match actor_id")
    tool = oi.get("tool")
    if tool is not None and (not isinstance(tool, str) or len(tool) > 64):
        raise IntentError("object.tool must be an item id")
    obj_intent: dict[str, Any] = {"actor_id": actor, "object_id": obj_id, "action": action}
    if tool is not None:
        obj_intent["tool"] = tool
    rng = DeterministicRNG.from_dict(ctx.st["rng"])
    seen_ids = {o["id"] for o in ctx.vis.snapshot(actor)["objects"]}
    actor_rec = _objects.actor_from_combatant({"statblock": ctx.st["statblocks"][actor]}, actor)
    result, new_obj = _objects.resolve_object(
        ctx.module,
        ctx.st["objects"],
        obj_intent,
        actor=actor_rec,
        actor_pos=dict(ctx.st["positions"][actor]),
        can_see=lambda pos: ctx.vis.can_see(actor, pos),
        known=lambda oid: oid in seen_ids,  # objects this actor's memory group has seen
        budget={"action": 1},
        rng=rng,
        event_id=ctx.st["event_id"] + 1,
        in_combat=False,
    )
    if _objects.is_rejection(result):
        raise IntentError(f"{result.get('reason')}: {result.get('detail')}", rejection=result)
    # First reveals only: a talk, scene or choice fallback may already have revealed one (#234).
    result["secrets_revealed"] = [s for s in result["secrets_revealed"] if s not in ctx.st["secrets"]]
    ctx.st["objects"] = new_obj
    ctx.st["rng"] = rng.to_dict()
    _advance(ctx)
    ev = ctx.event("object_result", actor, {"result": result})
    ctx.update_vis()
    full = {**copy.deepcopy(result), "event_id": ev["event_id"]}
    player = player_object_result(full)  # no DC, object HP or linked effects (MF1)
    if not ctx.module["settings"].get("shared_memory", True):
        player["secrets_revealed"] = []  # revealed to the actor only, through a viewer hook
    ctx.hook("object_used", ev["event_id"], {"result": player})
    ctx.hook("object_used", ev["event_id"], {"result": copy.deepcopy(player), "result_dm": full}, scope="dm")
    _reveal_secrets(ctx, ev["event_id"], list(result.get("secrets_revealed") or []), actor, "object", obj_id)
    if result.get("success"):
        for enc in ctx.module.get("encounters") or []:
            trig = enc.get("trigger") or {}
            if ctx.st["encounters"].get(enc["id"]) == "pending" and trig.get("type") == "object" and trig.get("object_id") == obj_id:
                _start_combat(ctx, enc, "object")
                return


def _exit_room(ctx: _Ctx, toward: str) -> str | None:
    for r in ctx.module["rooms"]:
        for ex in r.get("exits") or []:
            if isinstance(ex, dict) and ex.get("id") == toward:
                dest = ex.get("to_room")
                return dest if isinstance(dest, str) and dest else r["id"]
    return None


def _scout_room(ctx: _Ctx, toward: str) -> str:
    """Room an unambiguous `toward` looks into. Room ids win only when the id is not also an exit;
    callers reject the both-case before this runs."""
    rooms = {r["id"]: r for r in ctx.module["rooms"]}
    if toward in rooms:
        return toward
    dest = _exit_room(ctx, toward)
    if dest is not None:
        return dest
    raise IntentError("'toward' must be an exit id or a room id")


def _do_scout(ctx: _Ctx, actor: str, intent: dict[str, Any]) -> None:
    toward = _str_field(intent, "toward")
    # Optional toward_kind. Absent and unambiguous keeps the old resolution, so committed traces replay.
    # bad_action only when the id is both kinds and no kind was given, or a given kind does not match.
    rejection = screen_exploration_intent(ctx.st, intent, module=ctx.module, event_id=ctx.st["event_id"] + 1)
    if rejection is not None:
        raise IntentError(rejection["detail"], rejection=rejection)
    if intent.get("toward_kind") == "exit":
        rid = _exit_room(ctx, toward)
        if rid is None:
            raise IntentError("'toward' must be an exit id or a room id")
    else:
        rid = _scout_room(ctx, toward)
    _advance(ctx)
    ev = ctx.event("scouted", actor, {"toward": toward})
    tiles, objs, cast = _visible_in_room(ctx, [actor], rid)
    if tiles:
        room = next(r for r in ctx.module["rooms"] if r["id"] == rid)
        ctx.hook(
            "scene_enter",
            ev["event_id"],
            {"room_id": rid, "room_name": room["name"], "entered_by": [actor], "how": "scout", "visible_tile_ids": tiles, "visible_object_ids": objs, "visible_cast_ids": cast, "first_visit": rid not in ctx.st["rooms_visited"]},
        )


def _do_choose(ctx: _Ctx, actor: str, intent: dict[str, Any]) -> None:
    chid = _str_field(intent, "choice_id")
    opt_id = _str_field(intent, "option_id")
    if ctx.st["open_choice"] != chid:
        raise IntentError("there is no open choice with that id")
    ch = next(c for c in ctx.module["choices"] if c["id"] == chid)
    allowed = ctx.st["choices"][chid].get("for_actor_ids") or []
    if allowed and actor not in allowed:
        raise IntentError("this choice is not yours to make")
    opt = next((o for o in ch["options"] if o["id"] == opt_id), None)
    if opt is None:
        raise IntentError("unknown option for this choice")
    ctx.st["choices"][chid] = {"status": "answered", "option_id": opt_id, "by": actor}
    ctx.st["open_choice"] = None
    _advance(ctx)
    ev = ctx.event("choice_made", actor, {"choice_id": chid, "option_id": opt_id})
    res_id = opt.get("resolution")
    if res_id:
        res = next(r for r in ctx.module["resolutions"] if r["id"] == res_id)
        _end_session(ctx, res_id, res["outcome"], {"choice_id": chid, "option_id": opt_id, "event_id": ev["event_id"]})


def _do_retreat(ctx: _Ctx, actor: str, intent: dict[str, Any]) -> None:
    exit_id = _str_field(intent, "exit_id")
    ex, from_room = None, None
    for r in ctx.module["rooms"]:
        for e in r.get("exits") or []:
            if e["id"] == exit_id:
                ex, from_room = e, r["id"]
    if ex is None or not ex.get("leaves_module"):
        raise IntentError("that exit doesn't leave the module")
    start = dict(ctx.st["positions"][actor])
    dest = {"x": int(ex["pos"]["x"]), "y": int(ex["pos"]["y"])}
    cost = 0
    if start != dest:
        if _occupied(ctx, dest, actor):
            raise IntentError("the exit is occupied")
        cost = _path_cost(ctx, start, dest)
    ctx.st["positions"][actor] = dest
    ctx.st["departed"].append(actor)
    remaining = [p for p in ctx.party_ids if ctx.conscious(p)]
    complete = not remaining
    ev = ctx.event("retreated", actor, {"exit_id": exit_id, "from": start, "cost_ft": cost, "complete": complete})
    ctx.update_vis()
    ctx.hook("retreat", ev["event_id"], {"actor_ids": [actor], "via_exit": exit_id, "from_room": from_room, "complete": complete})
    if complete:
        _end_session(ctx, _ending(ctx, "on_retreat"), "retreat", {"exit_id": exit_id})
    else:
        _advance(ctx)


def _do_wait(ctx: _Ctx, actor: str, intent: dict[str, Any]) -> None:
    _advance(ctx)
    ctx.event("waited", actor, {})


_HANDLERS = {
    "move": _do_move,
    "talk": _do_talk,
    "interact": _do_interact,
    "scout": _do_scout,
    "choose": _do_choose,
    "retreat": _do_retreat,
    "wait": _do_wait,
}


# ---------------------------------------------------------------------------
# Public step API
# ---------------------------------------------------------------------------


def _result(status: str, error: str | None, state: dict[str, Any], ctx: _Ctx | None, **extra: Any) -> dict[str, Any]:
    out = {
        "status": status,
        "error": error,
        "state": state,
        "events": ctx.events if ctx else [],
        "hooks": ctx.hooks if ctx else [],
        "deltas": ctx.deltas if ctx else {},
        "mode": state.get("mode") if isinstance(state, dict) else None,
    }
    out.update(extra)
    return out


def step_exploration(state: dict[str, Any], intent: dict[str, Any], rules: RulesStore) -> dict[str, Any]:
    """Apply one intent. Pure: `state` is never mutated. Never raises on a bad intent."""
    if not isinstance(state, dict) or state.get("schema") != SESSION_SCHEMA:
        return _result("invalid_intent", "state is not an exploration session", state if isinstance(state, dict) else {}, None)
    try:
        if not isinstance(intent, dict):
            raise IntentError("intent must be an object")
        itype = intent.get("type")
        if not isinstance(itype, str) or not itype:
            raise IntentError("intent needs a 'type'")
        mode = state["mode"]
        if mode == "ended":
            raise IntentError("the session has ended")
        ctx = _Ctx(copy.deepcopy(state), rules)
        if mode == "combat":
            if itype == "retreat":
                _combat_retreat(ctx, intent)
            if itype in ("talk", "interact", "scout", "choose", "wait"):
                raise IntentError(f"'{itype}' is an exploration intent; the party is in combat")
            if itype == "start_encounter":
                raise IntentError("start_encounter is engine-only")
            _apply_combat_step(ctx, copy.deepcopy(intent))
            _combat_settle(ctx)
        else:
            if itype not in _HANDLERS:
                raise IntentError(f"unknown exploration intent type {itype[:32]!r}")
            actor = intent.get("actor_id")
            if not isinstance(actor, str) or actor not in ctx.party_ids:
                raise IntentError("actor_id must name a party member")
            if actor != active_actor(state):
                raise IntentError(NOT_YOUR_TURN)
            if not ctx.conscious(actor):
                raise IntentError("that party member can't act")
            _HANDLERS[itype](ctx, actor, intent)
        ctx.st["log"].append({"kind": "intent", "intent": copy.deepcopy(intent)})
        return _result("ok", None, ctx.finish(), ctx)
    except IntentError as exc:
        extra: dict[str, Any] = {"rejection": exc.rejection} if exc.rejection is not None else {}
        if exc.dm_detail:
            extra["dm_error"] = exc.dm_detail  # DM scope only
        return _result("invalid_intent", str(exc), state, None, **extra)
    except Exception as exc:  # noqa: BLE001 - a bad intent must never crash the session
        return _result("invalid_intent", f"engine_error: {type(exc).__name__}", state, None)


DM_HOOK_REFUSED = "The DM hook was refused."
_SLUG_RE = re.compile(r"[a-z0-9_-]{1,64}")
_TEXT_WINDOW = 12


def _module_texts(module: dict[str, Any]) -> list[str]:
    """DM-only module text: secrets, story fields, the hook and resolution text."""
    out = [module.get("hook")]
    out += [x.get("text") for x in module.get("secrets") or []]
    out += [x.get("text") for x in module.get("resolutions") or []]
    for key in ("rooms", "cast", "items"):
        out += [x.get("story") for x in module.get(key) or []]
    for o in module.get("objects") or []:
        out += list((o.get("story") or {}).values())
    return [t.lower() for t in out if isinstance(t, str) and t.strip()]


def _strings_in(v: Any) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return [s for k, x in v.items() for s in _strings_in(k) + _strings_in(x)]
    if isinstance(v, list):
        return [s for x in v for s in _strings_in(x)]
    return []


def _reject_module_text(module: dict[str, Any], payload: dict[str, Any]) -> None:
    """Defense in depth: no DM hook may carry module secret/story/hook text (exact match, or
    any shared case-insensitive run of at least _TEXT_WINDOW characters)."""
    values = [s.lower() for s in _strings_in(payload)]
    for t in _module_texts(module):
        windows = {t[i : i + _TEXT_WINDOW] for i in range(max(1, len(t) - _TEXT_WINDOW + 1))} if len(t) >= _TEXT_WINDOW else set()
        for v in values:
            if v == t or any(w in v for w in windows):
                raise IntentError("payload carries module secret or story text")


def _without_stage_ids(payload: dict[str, Any], stages: set[str]) -> dict[str, Any]:
    """`payload` for the DM-text filter, with only the exempt values blanked (#245): a stage
    field that is exactly a declared stage id, and a `reason` that is exactly this hook's
    declared `to_stage` (so it says nothing `to_stage` doesn't). Everything else is kept."""
    out = dict(payload)
    to_stage = payload.get("to_stage")
    for k in ("from_stage", "to_stage"):
        if isinstance(payload.get(k), str) and payload[k] in stages:
            out[k] = None
    if isinstance(to_stage, str) and to_stage in stages and payload.get("reason") == to_stage:
        out["reason"] = None
    return out


def emit_dm_hook(state: dict[str, Any], emit: dict[str, Any]) -> dict[str, Any]:
    """Validate and record a DM-layer hook (`arc_stage_changed` or `choice_prompt`).

    It gets the next event id and lands in the hooks list and the trace log.
    `arc_stage_changed` changes no game state. `choice_prompt` (MF6) must name a module
    choice with exactly that choice's options; it opens the choice (PlayerView.open_choice,
    `choose` is then accepted) and fires that choice's secret fallbacks (MF3). Refused while
    another choice is open, after the choice was answered, and when the session has ended.
    """
    try:
        if not isinstance(state, dict) or state.get("schema") != SESSION_SCHEMA:
            raise IntentError("state is not an exploration session")
        if not isinstance(emit, dict):
            raise IntentError("DMHookEmit must be an object")
        hook = emit.get("hook")
        if hook not in ("arc_stage_changed", "choice_prompt") or hook not in HOOK_TYPES:
            raise IntentError("DM hooks are arc_stage_changed or choice_prompt")
        scope = emit.get("scope")
        if scope not in ("party", "viewer", "dm"):
            raise IntentError("scope must be party, viewer or dm")
        payload = emit.get("payload")
        if not isinstance(payload, dict):
            raise IntentError("payload must be an object")
        if len(_canon(payload)) > 4000:
            raise IntentError("payload is too large")
        viewer_ids = None
        party_ids = [p["id"] for p in state["party"]]
        if scope == "viewer":
            viewer_ids = emit.get("viewer_ids")
            if not isinstance(viewer_ids, list) or not viewer_ids or any(v not in party_ids for v in viewer_ids):
                raise IntentError("viewer scope needs viewer_ids naming party members")
        extra = set(emit) - {"hook", "scope", "payload", "viewer_ids"}
        if extra:
            raise IntentError(f"unknown DMHookEmit keys {sorted(extra)[:4]}")
        allowed = hook_fact_keys(hook)
        unknown = [k for k in payload if k not in allowed]
        if unknown:
            raise IntentError(f"{hook} payload has unknown keys {sorted(str(k) for k in unknown)[:4]}")
        if hook == "arc_stage_changed":
            arc = state["module"].get("arc") or {}
            stages = {st["id"] for st in arc.get("stages") or []}
            _reject_module_text(state["module"], _without_stage_ids(payload, stages))
            for k in ("arc_id", "to_stage", "reason"):
                if not isinstance(payload.get(k), str):
                    raise IntentError(f"arc_stage_changed payload needs string {k}")
            if payload["arc_id"] != arc.get("id"):
                raise IntentError("arc_id is not the module arc")
            if payload["to_stage"] not in stages:
                raise IntentError("to_stage is not a module arc stage")
            fs = payload.get("from_stage")
            if fs is not None and (not isinstance(fs, str) or fs not in stages):
                raise IntentError("from_stage must be absent, null or a module arc stage")
            if not _SLUG_RE.fullmatch(payload["reason"]):
                raise IntentError("reason must be a slug of at most 64 characters [a-z0-9_-]")
        else:
            if scope != "party" or "viewer_ids" in emit:  # PlayerView.open_choice shows it to every seat
                raise IntentError("choice_prompt is party-wide: scope party, with no viewer_ids")
            if state["mode"] == "ended":
                raise IntentError("the session has ended")
            chid = payload.get("choice_id")
            ch = next((c for c in state["module"].get("choices") or [] if c["id"] == chid), None) if isinstance(chid, str) else None
            if ch is None:
                raise IntentError("choice_prompt must name a module choice")
            if payload.get("prompt") != ch["prompt"]:
                raise IntentError("choice_prompt prompt must be the module choice's prompt")
            if "for_actor_ids" not in payload:
                raise IntentError("choice_prompt payload needs for_actor_ids (may be empty)")
            if payload.get("options") != [{"id": o["id"], "label": o["label"]} for o in ch["options"]]:
                raise IntentError("choice_prompt options must match the module choice")
            # The prompt and labels are the module's player-facing text, checked exactly above;
            # everything else must not carry DM text.
            _reject_module_text(state["module"], {k: v for k, v in payload.items() if k not in ("prompt", "options")})
            fa = payload.get("for_actor_ids")
            if not isinstance(fa, list) or any(not isinstance(v, str) or v not in party_ids for v in fa):
                raise IntentError("for_actor_ids must name party members")
            if state["choices"].get(chid, {}).get("status") == "answered":
                raise IntentError("that choice was already made")
            if state.get("open_choice") not in (None, chid):
                raise IntentError("another choice is open")
        st = copy.deepcopy(state)
        ctx = _Ctx(st, None)  # type: ignore[arg-type]
        cs = _cstate(st)
        turn = cs["round"] if cs is not None else st["turn"]
        ev = ctx.event("dm_hook", None, {"hook": hook, "scope": scope}, turn=int(turn))
        ctx.hook(hook, ev["event_id"], copy.deepcopy(payload), scope=scope, viewer_ids=viewer_ids)
        if hook == "choice_prompt":
            chid = payload["choice_id"]
            st["choices"][chid] = {"status": "open", "option_id": None, "by": None, "for_actor_ids": list(payload.get("for_actor_ids") or []), "prompt": dict(_choice_payload(next(c for c in st["module"]["choices"] if c["id"] == chid)), prompt=payload["prompt"], for_actor_ids=list(payload.get("for_actor_ids") or []))}
            st["open_choice"] = chid
            lead = (ctx.present_party() or ctx.party_ids)[0]
            for sec in st["module"].get("secrets") or []:
                fb = sec.get("fallback") or {}
                if fb.get("trigger") == "choice" and fb.get("choice") == chid:
                    _reveal_secrets(ctx, ev["event_id"], [sec["id"]], lead, "scene", chid)
        st["dm_hooks"].append({"event_id": ev["event_id"], "hook": hook, "scope": scope})
        st["log"].append({"kind": "dm_hook", "emit": copy.deepcopy(emit)})
        return _result("ok", None, ctx.finish(), ctx)
    except IntentError as exc:  # player-safe error; the reason is DM scope
        return _result("invalid_intent", DM_HOOK_REFUSED, state if isinstance(state, dict) else {}, None, dm_error=str(exc))
    except Exception as exc:  # noqa: BLE001
        return _result("invalid_intent", DM_HOOK_REFUSED, state if isinstance(state, dict) else {}, None, dm_error=f"engine_error: {type(exc).__name__}")


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def _vis_of(state: dict[str, Any]) -> Any:
    return VisibilityService.from_state(state["module"], state["visibility"])


def _members(state: dict[str, Any]) -> list[dict[str, Any]]:
    ctx = _Ctx.__new__(_Ctx)
    ctx.st = state
    ctx.module = state["module"]
    return _party_members(ctx)


def player_view(state: dict[str, Any], viewer_id: str) -> dict[str, Any]:
    """contracts.PlayerView for one party member. Player-safe by construction."""
    party_ids = [p["id"] for p in state["party"]]
    if viewer_id not in party_ids:
        raise ValueError("viewer_id must name a party member")
    vis = _vis_of(state)
    known = sorted(sid for sid, rec in state["secrets"].items() if viewer_id in rec["revealed_to"])
    open_choice = None
    if state.get("open_choice"):
        open_choice = copy.deepcopy(state["choices"][state["open_choice"]]["prompt"])
    hooks = [
        copy.deepcopy(h)
        for h in state["hooks"]
        if h["scope"] == "party" or (h["scope"] == "viewer" and viewer_id in (h.get("viewer_ids") or []))
    ][-PLAYER_VIEW_HOOKS:]
    room = None if viewer_id in state["departed"] else room_of(state["module"], state["positions"][viewer_id])
    return {
        "viewer_id": viewer_id,
        "event_id": int(state["event_id"]),
        "mode": state["mode"],
        "map": vis.snapshot(viewer_id),
        "party": _members(state),
        "room_id": room,
        "known_secrets": known,
        "open_choice": open_choice,
        "hooks": hooks,
        "active_actor_id": active_actor(state) if active_actor(state) in party_ids else None,
    }


def table_view(state: dict[str, Any]) -> dict[str, Any]:
    """contracts.TableView: the union of what the party sees now."""
    return {"event_id": int(state["event_id"]), "mode": state["mode"], "map": _vis_of(state).table_snapshot(), "party": _members(state)}


def dm_view(state: dict[str, Any]) -> dict[str, Any]:
    """contracts.DMView. DM scope: never send this to a player."""
    vis = _vis_of(state)
    return {
        "event_id": int(state["event_id"]),
        "mode": state["mode"],
        "module_id": state["module_id"],
        "state": copy.deepcopy(state),
        "per_viewer": {p["id"]: vis.snapshot(p["id"]) for p in state["party"]},
    }


# ---------------------------------------------------------------------------
# Trace, digest, replay
# ---------------------------------------------------------------------------


def session_digest(state: dict[str, Any]) -> str:
    """sha256 of the canonical final state, without VOLATILE_STATE_KEYS."""
    body = {k: v for k, v in state.items() if k not in VOLATILE_STATE_KEYS}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()


def build_trace(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": TRACE_SCHEMA,
        "kind": "dm_exploration",
        "module_id": state["module_id"],
        "module_sha256": state["module_sha256"],
        "seed": int(state["seed"]),
        "party": [{"seat_id": p["id"], "prefab_id": p["prefab_id"], "seat": p["seat"], **({"policy": p["policy"]} if p["policy"] else {})} for p in state["party"]],
        "steps": copy.deepcopy(state["log"]),
        "final": {
            "event_id": int(state["event_id"]),
            "mode": state["mode"],
            "turn": int(state["turn"]),
            "resolution": copy.deepcopy(state["resolution"]),
            "digest": session_digest(state),
        },
    }


def replay_exploration(trace: dict[str, Any], module: dict[str, Any], rules: RulesStore) -> dict[str, Any]:
    """Re-run a trace from scratch. `deterministic_match` is True when every step is accepted
    again and the final digest matches the recorded one."""
    out: dict[str, Any] = {"deterministic_match": False, "module_match": False, "steps": 0, "error": None, "digest": None, "expected_digest": None}
    try:
        out["expected_digest"] = trace["final"]["digest"]
        out["module_match"] = module_sha256(module) == trace["module_sha256"]
        if not out["module_match"]:
            out["error"] = "module sha256 differs from the trace"
            return out
        state = new_session(module, trace["party"], int(trace["seed"]), rules)
        for i, entry in enumerate(trace["steps"]):
            if entry.get("kind") == "dm_hook":
                res = emit_dm_hook(state, entry["emit"])
            else:
                res = step_exploration(state, entry["intent"], rules)
            if res["status"] != "ok":
                out["error"] = f"step {i} refused on replay: {res['error']}"
                out["steps"] = i
                return out
            state = res["state"]
        out["steps"] = len(trace["steps"])
        out["digest"] = session_digest(state)
        out["final_event_id"] = int(state["event_id"])
        out["deterministic_match"] = out["digest"] == out["expected_digest"] and state["event_id"] == trace["final"]["event_id"]
        if not out["deterministic_match"]:
            out["error"] = "final digest differs"
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


# ---------------------------------------------------------------------------
# Scripted fixture playthrough (demo for I2)
# ---------------------------------------------------------------------------

FIXTURE_SEED = 7
FIXTURE_PARTY = [
    {"seat_id": "bram", "prefab_id": "bram", "seat": "ai", "policy": "heuristic"},
    {"seat_id": "talia", "prefab_id": "talia", "seat": "ai", "policy": "heuristic"},
    {"seat_id": "aldric", "prefab_id": "aldric", "seat": "ai", "policy": "heuristic"},
]


def _true_path(state: dict[str, Any], start: dict[str, int], goal_cells: set[tuple[int, int]], blocked: set[tuple[int, int]]) -> list[tuple[int, int]] | None:
    """DM-side shortest path (5-ft steps, diagonals cost 5 like engine movement)."""
    mod = state["module"]
    b = mod["map"]["bounds"]
    walls = {tuple(w) for w in engine_terrain(mod, _obj_states_map(state["module"], state["objects"]))["walls"]}
    s = (int(start["x"]), int(start["y"]))
    heap: list[tuple[int, tuple[int, int]]] = [(0, s)]
    prev: dict[tuple[int, int], tuple[int, int] | None] = {s: None}
    dist = {s: 0}
    while heap:
        d, cur = heapq.heappop(heap)
        if cur in goal_cells:
            path = []
            node: tuple[int, int] | None = cur
            while node is not None:
                path.append(node)
                node = prev[node]
            return path[::-1]
        if d > dist.get(cur, 1 << 30):
            continue
        for dx in (-5, 0, 5):
            for dy in (-5, 0, 5):
                if dx == dy == 0:
                    continue
                n = (cur[0] + dx, cur[1] + dy)
                if not (b["min_x"] <= n[0] <= b["max_x"] and b["min_y"] <= n[1] <= b["max_y"]) or n in walls or n in blocked:
                    continue
                if dx and dy and ((cur[0] + dx, cur[1]) in walls or (cur[0], cur[1] + dy) in walls):
                    continue
                nd = d + 5
                if nd < dist.get(n, 1 << 30):
                    dist[n] = nd
                    prev[n] = cur
                    heapq.heappush(heap, (nd, n))
    return None


def _step_toward(state: dict[str, Any], actor: str, goal_cells: set[tuple[int, int]]) -> dict[str, Any] | None:
    others = set()
    for p in state["party"]:
        if p["id"] != actor and p["id"] not in state["departed"]:
            others.add((state["positions"][p["id"]]["x"], state["positions"][p["id"]]["y"]))
    for cs in state["cast"].values():
        if not cs["removed"]:
            others.add((cs["pos"]["x"], cs["pos"]["y"]))
    path = _true_path(state, state["positions"][actor], goal_cells - others, others)
    if not path or len(path) < 2:
        return None
    hop = path[min(len(path) - 1, EXPLORATION_MOVE_FT // 5)]
    return {"type": "move", "actor_id": actor, "to": {"x": hop[0], "y": hop[1]}}


def play_fixture_script(rules: RulesStore, *, seed: int = FIXTURE_SEED, module: dict[str, Any] | None = None) -> dict[str, Any]:
    """Scripted playthrough of the fixture: start, open door, fight (heuristic AI on both
    sides), lever, vault door, chest, talk to Wren, choice, resolution. Returns the trace.

    Exploration intents are scripted (Bram leads; the others wait); combat turns come from
    `ai_players.run_ai_turns`. Raises RuntimeError if the script gets stuck.
    """
    from .module import load_fixture

    mod = module if module is not None else load_fixture()
    state = new_session(mod, copy.deepcopy(FIXTURE_PARTY), seed, rules)
    lead = "bram"

    def submit(intent: dict[str, Any]) -> None:
        nonlocal state
        res = step_exploration(state, intent, rules)
        if res["status"] != "ok":
            raise RuntimeError(f"fixture script step refused: {intent} -> {res['error']}")
        state = res["state"]
        if state["mode"] == "combat":
            run = ai_players.run_ai_turns(state, rules, max_steps=600, combat_only=True)
            state = run["state"]
            if state["mode"] == "combat":
                raise RuntimeError("combat did not finish")

    def lead_turn(make: Any) -> None:
        """Others wait until it is the lead's turn, then the lead acts."""
        for _ in range(8):
            if state["mode"] != "exploration":
                return
            act = active_actor(state)
            if act == lead:
                submit(make())
                return
            submit({"type": "wait", "actor_id": act})
        raise RuntimeError("lead never got a turn")

    def walk_to(cells: set[tuple[int, int]]) -> None:
        for _ in range(20):
            p = state["positions"][lead]
            if (p["x"], p["y"]) in cells or state["mode"] != "exploration":
                return
            mv = _step_toward(state, lead, cells)
            if mv is None:
                raise RuntimeError(f"no path toward {sorted(cells)}")
            lead_turn(lambda mv=mv: mv)
        raise RuntimeError("walk did not arrive")

    def adjacent(pos: dict[str, int]) -> set[tuple[int, int]]:
        return {(pos["x"] + dx, pos["y"] + dy) for dx in (-5, 0, 5) for dy in (-5, 0, 5) if dx or dy}

    def use(obj_id: str, action: str, until: str | None = None, tries: int = 30) -> None:
        o = next(x for x in mod["objects"] if x["id"] == obj_id)
        walk_to(adjacent(o["pos"]))
        for _ in range(tries):
            lead_turn(lambda: {"type": "interact", "actor_id": lead, "object": {"actor_id": lead, "object_id": obj_id, "action": action}})
            if until is None or _obj_states_map(state["module"], state["objects"])[obj_id] == until:
                return
        raise RuntimeError(f"{obj_id}.{action} never reached {until}")

    use("door-guard", "open", "open")
    walk_to({(30, 30)})  # into the guardroom: the goblins attack
    if state["mode"] == "ended":
        return build_trace(state)
    use("lever-01", "pull", "down")
    use("vault-door", "pick", "open")
    walk_to({(c[0], c[1]) for c in room_cells(next(r for r in mod["rooms"] if r["id"] == "vault"))})
    use("chest-01", "open")
    wren = state["cast"]["wren"]["pos"]
    walk_to(adjacent(wren))
    lead_turn(lambda: {"type": "talk", "actor_id": lead, "target_id": "wren", "text": "Who chained you here, and why?"})
    # --- DM stub --------------------------------------------------------------------
    # The engine never prompts a choice itself (MF6). Here the script plays the DM layer:
    # the party stands in the choice's room, so it emits the module's choice_prompt
    # through emit_dm_hook, which opens the choice and lets `choose` through.
    choice = next(c for c in mod["choices"] if c["id"] == "wren-fate")
    assert room_of(mod, state["positions"][lead]) == choice["room"]
    dm = emit_dm_hook(state, choice_prompt_emit(mod, "wren-fate"))
    if dm["status"] != "ok":
        raise RuntimeError(f"DM stub choice_prompt refused: {dm['error']}")
    state = dm["state"]
    # ---------------------------------------------------------------------------------
    lead_turn(lambda: {"type": "choose", "actor_id": lead, "choice_id": "wren-fate", "option_id": "hand-over"})
    return build_trace(state)


__all__ = [
    "SESSION_SCHEMA",
    "TRACE_SCHEMA",
    "EXPLORATION_INTENTS",
    "new_session",
    "step_exploration",
    "emit_dm_hook",
    "choice_prompt_emit",
    "active_actor",
    "build_start_encounter",
    "player_view",
    "table_view",
    "dm_view",
    "session_digest",
    "build_trace",
    "replay_exploration",
    "module_sha256",
    "play_fixture_script",
]
