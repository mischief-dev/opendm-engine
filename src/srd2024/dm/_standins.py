"""Thin stand-ins for the visibility service (#221) and object resolution (#223).

The exploration loop (#220) codes against the public APIs that workers A and B ship in
`srd2024.dm.visibility` and `srd2024.dm.objects`. Until those land, `exploration.py`
falls back to these stand-ins through a small adapter (see `exploration._backends`).
They implement the same signatures with deliberately simple rules:

- Visibility: a viewer sees every in-bounds tile within `sight_range_ft` that has engine
  line of sight (`has_line_of_sight` over `module.engine_terrain(object states)`). Tiles that
  leave view become `remembered`, never hidden again. Party tokens are always shown to the
  party; other tokens only while their tile is visible. Objects appear once their tile is
  seen and update only while in view.
- Objects: `auto` and `check` actions for doors, levers and containers, with tools, reuse,
  links, secrets and item hand-over. `damage` (bash) is refused as `bad_action`.

Delete this file once both real modules are merged; nothing else imports it.
"""

from __future__ import annotations

import copy
from typing import Any, Callable

from srd2024.engine.combat import distance_ft, has_line_of_sight

from .contracts import tile_id
from .module import engine_terrain, object_state_flags, room_of

# ---------------------------------------------------------------------------
# Visibility stand-in
# ---------------------------------------------------------------------------


def _hp_band(hp: int, hp_max: int) -> str:
    if hp <= 0:
        return "down"
    if hp >= hp_max:
        return "unhurt"
    if hp * 2 <= hp_max:
        return "bloodied"
    return "hurt"


class VisibilityService:
    """Stand-in for `srd2024.dm.visibility.VisibilityService` (same public API)."""

    def __init__(self, module: dict[str, Any], party_ids: list[str]) -> None:
        self.module = module
        self.party_ids = [str(p) for p in party_ids]
        b = module["map"]["bounds"]
        self.bounds = {k: int(b[k]) for k in ("min_x", "min_y", "max_x", "max_y")}
        self.sight = int((module.get("settings") or {}).get("sight_range_ft", 120))
        self.walls = {(int(w[0]), int(w[1])) for w in module["map"].get("walls") or []}
        self.objects = {o["id"]: o for o in module.get("objects") or []}
        self.event_id = 0
        self.turn = 0
        self.object_states: dict[str, str] = {o["id"]: o["start_state"] for o in module.get("objects") or []}
        self.viewers: dict[str, dict[str, Any]] = {
            v: {"tiles": {}, "tokens": {}, "objects": {}} for v in self.party_ids
        }

    # -- static tiles ---------------------------------------------------------
    def _all_tiles(self) -> list[tuple[int, int]]:
        b = self.bounds
        return [(x, y) for x in range(b["min_x"], b["max_x"] + 1, 5) for y in range(b["min_y"], b["max_y"] + 1, 5)]

    def _tile(self, x: int, y: int) -> dict[str, Any]:
        terrain = "floor"
        blocks = (x, y) in self.walls
        if blocks:
            terrain = "wall"
        for o in self.objects.values():
            if (int(o["pos"]["x"]), int(o["pos"]["y"])) == (x, y) and not o.get("hidden"):
                if o.get("kind") == "door":
                    terrain = "door"
                flags = object_state_flags(o, self.object_states.get(o["id"], o["start_state"]))
                blocks = blocks or flags["blocks_move"] or flags["blocks_sight"]
        return {
            "id": f"{x},{y}",
            "pos": {"x": x, "y": y},
            "terrain": terrain,
            "blocks_sight": blocks,
            "blocks_move": blocks,
            "cover": "none",
            "light": "bright",
            "room_id": room_of(self.module, [x, y]),
        }

    def _object_view(self, oid: str) -> dict[str, Any]:
        o = self.objects[oid]
        st = self.object_states.get(oid, o["start_state"])
        acts = [a["id"] for a in o.get("actions") or [] if st in (a.get("from_states") or [])]
        return {"id": oid, "kind": o["kind"], "pos": {"x": int(o["pos"]["x"]), "y": int(o["pos"]["y"])}, "state": st, "name": o["name"], "actions": acts}

    def _token_view(self, tok: dict[str, Any]) -> dict[str, Any]:
        side = tok.get("side") or "neutral"
        view: dict[str, Any] = {"id": str(tok["id"]), "pos": {"x": int(tok["pos"]["x"]), "y": int(tok["pos"]["y"])}, "detail": "full", "side": side}
        if tok.get("name") is not None:
            view["name"] = str(tok["name"])
        hp, hp_max = int(tok.get("hp", 1)), max(1, int(tok.get("hp_max", 1)))
        if side == "party":
            view["hp"], view["hp_max"] = hp, hp_max
        else:
            view["hp_band"] = _hp_band(hp, hp_max)
        view["conditions"] = sorted(str(c) for c in tok.get("conditions") or [])
        return view

    # -- core -----------------------------------------------------------------
    def _visible_from(self, pos: dict[str, Any], terrain: dict[str, Any], blind: bool) -> set[str]:
        if blind:
            return {tile_id(pos)}
        out: set[str] = set()
        for x, y in self._all_tiles():
            tgt = {"x": x, "y": y}
            if distance_ft(pos, tgt) > self.sight:
                continue
            if has_line_of_sight(pos, tgt, terrain):
                out.add(f"{x},{y}")
        out.add(tile_id(pos))
        return out

    def update(self, *, event_id: int, turn: int, tokens: list[dict[str, Any]], object_states: dict[str, str]) -> dict[str, dict[str, Any]]:
        self.event_id, self.turn = int(event_id), int(turn)
        old_states = dict(self.object_states)
        self.object_states = {**self.object_states, **{str(k): str(v) for k, v in (object_states or {}).items()}}
        terrain = engine_terrain(self.module, self.object_states)
        by_id = {str(t["id"]): t for t in tokens}
        deltas: dict[str, dict[str, Any]] = {}
        for vid, mem in self.viewers.items():
            me = by_id.get(vid)
            blind = bool(me and "blinded" in (me.get("conditions") or []))
            visible = self._visible_from(me["pos"], terrain, blind) if me else set()
            delta = self._empty_delta(vid)
            for tid in sorted(visible):
                if mem["tiles"].get(tid) != "visible":
                    x, y = (int(v) for v in tid.split(","))
                    delta["newly_visible"].append(self._tile(x, y))
            for tid, st in sorted(mem["tiles"].items()):
                if st == "visible" and tid not in visible:
                    mem["tiles"][tid] = "remembered"
                    delta["newly_remembered"].append(tid)
            for tid in visible:
                mem["tiles"][tid] = "visible"
            # Tokens: party always, others only on visible tiles.
            now: dict[str, dict[str, Any]] = {}
            for tid_, tok in sorted(by_id.items()):
                if tok.get("side") == "party" or tile_id(tok["pos"]) in visible:
                    now[tid_] = self._token_view(tok)
            for tid_, tv in now.items():
                if tid_ not in mem["tokens"]:
                    delta["tokens_appeared"].append(tv)
                elif mem["tokens"][tid_] != tv:
                    delta["tokens_moved"].append(tv)
            for tid_ in sorted(mem["tokens"]):
                if tid_ not in now:
                    delta["tokens_disappeared"].append(tid_)
            mem["tokens"] = now
            # Objects: appear when first seen; change only while in view.
            for oid, o in sorted(self.objects.items()):
                if o.get("hidden"):
                    continue
                if tile_id(o["pos"]) not in visible:
                    continue
                ov = self._object_view(oid)
                if oid not in mem["objects"]:
                    delta["objects_appeared"].append(ov)
                elif mem["objects"][oid] != ov:
                    delta["objects_changed"].append(ov)
                mem["objects"][oid] = ov
            deltas[vid] = delta
        del old_states
        return deltas

    def _empty_delta(self, vid: str) -> dict[str, Any]:
        return {
            "viewer_id": vid,
            "event_id": self.event_id,
            "turn": self.turn,
            "newly_visible": [],
            "newly_remembered": [],
            "tokens_appeared": [],
            "tokens_moved": [],
            "tokens_disappeared": [],
            "objects_appeared": [],
            "objects_changed": [],
        }

    def snapshot(self, viewer_id: str) -> dict[str, Any]:
        mem = self.viewers[viewer_id]
        tiles = []
        for tid in sorted(mem["tiles"], key=lambda t: tuple(int(v) for v in t.split(","))):
            x, y = (int(v) for v in tid.split(","))
            tiles.append(self._tile(x, y))
        return {
            "viewer_id": viewer_id,
            "event_id": self.event_id,
            "turn": self.turn,
            "bounds": dict(self.bounds),
            "tiles": tiles,
            "visibility": dict(sorted(mem["tiles"].items())),
            "tokens": [copy.deepcopy(mem["tokens"][k]) for k in sorted(mem["tokens"])],
            "objects": [copy.deepcopy(mem["objects"][k]) for k in sorted(mem["objects"])],
        }

    def table_snapshot(self) -> dict[str, Any]:
        vis: dict[str, str] = {}
        tokens: dict[str, Any] = {}
        objects: dict[str, Any] = {}
        for mem in self.viewers.values():
            for tid, st in mem["tiles"].items():
                if vis.get(tid) != "visible":
                    vis[tid] = st
            tokens.update(mem["tokens"])
            for oid, ov in mem["objects"].items():
                objects.setdefault(oid, ov)
        tiles = []
        for tid in sorted(vis, key=lambda t: tuple(int(v) for v in t.split(","))):
            x, y = (int(v) for v in tid.split(","))
            tiles.append(self._tile(x, y))
        return {
            "viewer_id": "table",
            "event_id": self.event_id,
            "turn": self.turn,
            "bounds": dict(self.bounds),
            "tiles": tiles,
            "visibility": dict(sorted(vis.items())),
            "tokens": [copy.deepcopy(tokens[k]) for k in sorted(tokens)],
            "objects": [copy.deepcopy(objects[k]) for k in sorted(objects)],
        }

    def dm_snapshot(self) -> dict[str, Any]:
        return {vid: self.snapshot(vid) for vid in self.party_ids}

    def visible_tile_ids(self, viewer_id: str) -> list[str]:
        mem = self.viewers.get(viewer_id) or {"tiles": {}}
        return sorted(t for t, st in mem["tiles"].items() if st == "visible")

    def can_see(self, viewer_id: str, pos: Any) -> bool:
        mem = self.viewers.get(viewer_id)
        return bool(mem) and mem["tiles"].get(tile_id(pos)) == "visible"

    def party_can_see(self, pos: Any) -> bool:
        return any(self.can_see(v, pos) for v in self.party_ids)

    def reveal(self, viewer_ids: list[str], tile_ids: list[str], event_id: int) -> dict[str, dict[str, Any]]:
        self.event_id = int(event_id)
        out: dict[str, dict[str, Any]] = {}
        for vid in viewer_ids:
            mem = self.viewers.get(vid)
            if mem is None:
                continue
            d = self._empty_delta(vid)
            for tid in tile_ids:
                if tid not in mem["tiles"]:
                    mem["tiles"][tid] = "remembered"
                    x, y = (int(v) for v in tid.split(","))
                    d["newly_visible"].append(self._tile(x, y))
            out[vid] = d
        return out

    def to_state(self) -> dict[str, Any]:
        return {
            "party_ids": list(self.party_ids),
            "event_id": self.event_id,
            "turn": self.turn,
            "object_states": dict(sorted(self.object_states.items())),
            "viewers": copy.deepcopy(self.viewers),
        }

    @classmethod
    def from_state(cls, module: dict[str, Any], state: dict[str, Any]) -> "VisibilityService":
        svc = cls(module, list(state["party_ids"]))
        svc.event_id = int(state["event_id"])
        svc.turn = int(state["turn"])
        svc.object_states = dict(state["object_states"])
        svc.viewers = copy.deepcopy(state["viewers"])
        return svc


# ---------------------------------------------------------------------------
# Objects stand-in
# ---------------------------------------------------------------------------


def initial_object_state(module: dict[str, Any]) -> dict[str, Any]:
    return {
        "objects": {
            o["id"]: {"state": o["start_state"], "uses": {}, **({"hp": int(o["hp"])} if "hp" in o else {})}
            for o in module.get("objects") or []
        },
        "contents": {o["id"]: list(o.get("contents") or []) for o in module.get("objects") or [] if o.get("contents")},
        "inventory": {},
        "secrets_fired": [],
    }


def give_starting_items(state: dict[str, Any], actor_id: str, item_ids: list[str]) -> dict[str, Any]:
    out = copy.deepcopy(state)
    inv = out["inventory"].setdefault(str(actor_id), [])
    for it in item_ids or []:
        if it not in inv:
            inv.append(str(it))
    return out


def actor_from_combatant(c: dict[str, Any]) -> dict[str, Any]:
    sb = c.get("statblock") if isinstance(c.get("statblock"), dict) else c
    return {
        "id": str(c.get("id")),
        "ability_mods": dict(sb.get("ability_mods") or {}),
        "skills": dict(sb.get("skills") or {}),
    }


def object_states_map(obj_state: dict[str, Any]) -> dict[str, str]:
    return {oid: str(o["state"]) for oid, o in sorted((obj_state.get("objects") or {}).items())}


def blocking_states(module: dict[str, Any], obj_state: dict[str, Any]) -> dict[str, str]:
    return object_states_map(obj_state)


def inventory_of(obj_state: dict[str, Any], actor_id: str) -> list[str]:
    return list((obj_state.get("inventory") or {}).get(str(actor_id)) or [])


def object_views_for(module: dict[str, Any], obj_state: dict[str, Any], ids: list[str]) -> list[dict[str, Any]]:
    objs = {o["id"]: o for o in module.get("objects") or []}
    out = []
    for oid in ids:
        o = objs.get(oid)
        if o is None:
            continue
        st = obj_state["objects"][oid]["state"]
        acts = [a["id"] for a in o.get("actions") or [] if st in (a.get("from_states") or [])]
        out.append({"id": oid, "kind": o["kind"], "pos": dict(o["pos"]), "state": st, "name": o["name"], "actions": acts})
    return out


def is_rejection(x: Any) -> bool:
    return isinstance(x, dict) and "reason" in x and "state_after" not in x


def _reject(event_id: int, intent: dict[str, Any], reason: str, detail: str) -> dict[str, Any]:
    return {
        "event_id": int(event_id),
        "actor_id": str(intent.get("actor_id")),
        "object_id": str(intent.get("object_id")),
        "action": str(intent.get("action")),
        "reason": reason,
        "detail": detail,
    }


def resolve_object(
    module: dict[str, Any],
    obj_state: dict[str, Any],
    intent: dict[str, Any],
    *,
    actor: dict[str, Any],
    actor_pos: dict[str, Any],
    can_see: Callable[[Any], bool],
    budget: dict[str, int],
    rng: Any,
    event_id: int,
    in_combat: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    objs = {o["id"]: o for o in module.get("objects") or []}
    oid = intent.get("object_id")
    obj = objs.get(oid) if isinstance(oid, str) else None
    if obj is None or obj.get("hidden"):
        return _reject(event_id, intent, "unknown_object", "There is nothing like that here."), obj_state
    if not can_see(obj["pos"]):
        return _reject(event_id, intent, "not_visible", "You can't see that from here."), obj_state
    if distance_ft(actor_pos, obj["pos"]) > 5:
        return _reject(event_id, intent, "out_of_reach", "It's out of reach."), obj_state
    act = next((a for a in obj.get("actions") or [] if a.get("id") == intent.get("action")), None)
    if act is None:
        return _reject(event_id, intent, "bad_action", "That doesn't work on it."), obj_state
    cur = obj_state["objects"][oid]["state"]
    if cur not in act.get("from_states") or []:
        reason = "barred" if cur == "barred" else ("locked" if cur == "locked" else "wrong_state")
        return _reject(event_id, intent, reason, f"It is {cur}."), obj_state
    if act.get("tool") and act["tool"] not in inventory_of(obj_state, actor["id"]):
        return _reject(event_id, intent, "missing_tool", "You need a tool for that."), obj_state
    reuse = act.get("reuse", "unlimited")
    used = int(obj_state["objects"][oid]["uses"].get(act["id"], 0))
    if (reuse == "once" and used >= 1) or (isinstance(reuse, int) and used >= reuse):
        return _reject(event_id, intent, "no_uses_left", "That can't be done again."), obj_state
    cost = dict(act.get("cost") or {"action": 1})
    if int(cost.get("action", 0)) > int(budget.get("action", 0)):
        return _reject(event_id, intent, "insufficient_actions", "You have no action left."), obj_state
    mode = act.get("resolve", "auto")
    if mode == "damage":
        return _reject(event_id, intent, "bad_action", "That isn't supported yet."), obj_state

    new = copy.deepcopy(obj_state)
    rolls: list[dict[str, Any]] = []
    success = True
    if mode == "check":
        chk = act["check"]
        skill = str(chk["skill"])
        mods = actor.get("skills") or {}
        mod = mods.get(skill.replace("_", "-"), mods.get(skill))
        if mod is None:
            mod = int((actor.get("ability_mods") or {}).get(chk.get("ability") or skill[:3], 0))
        d20 = rng.roll_d20("normal")
        total = int(d20["chosen"]) + int(mod)
        success = total >= int(chk["dc"])
        rolls.append({"kind": "check", "skill": skill, "dc": int(chk["dc"]), "rolls": list(d20["rolls"]), "modifier": int(mod), "total": total, "success": success})
    branch = act.get("on_success" if success else "on_failure") or {}
    before = cur
    flags_before = object_state_flags(obj, before)
    if branch.get("set_state"):
        new["objects"][oid]["state"] = branch["set_state"]
    after = new["objects"][oid]["state"]
    linked: list[dict[str, Any]] = []
    sight_changed = flags_before != object_state_flags(obj, after)
    for link in branch.get("links") or []:
        tgt = objs[link["object_id"]]
        tb = new["objects"][tgt["id"]]["state"]
        if link.get("from_states") and tb not in link["from_states"]:
            continue
        new["objects"][tgt["id"]]["state"] = link["set_state"]
        linked.append({"object_id": tgt["id"], "state_before": tb, "state_after": link["set_state"]})
        if object_state_flags(tgt, tb) != object_state_flags(tgt, link["set_state"]):
            sight_changed = True
    secrets: list[str] = []
    for sid in branch.get("reveal_secrets") or []:
        if sid not in new["secrets_fired"]:
            new["secrets_fired"].append(sid)
            secrets.append(sid)
    items: list[dict[str, Any]] = []
    for it in branch.get("give_items") or []:
        pool = new["contents"].get(oid) or []
        if it in pool:
            pool.remove(it)
            new["inventory"].setdefault(actor["id"], []).append(it)
            items.append({"item_id": it, "from_id": oid, "to_id": actor["id"]})
    new["objects"][oid]["uses"][act["id"]] = used + 1
    result = {
        "event_id": int(event_id),
        "actor_id": actor["id"],
        "object_id": oid,
        "action": act["id"],
        "success": success,
        "state_before": before,
        "state_after": after,
        "rolls": rolls,
        "costs": {"action": int(cost.get("action", 0)), "movement_ft": int(cost.get("movement_ft", 0))},
        "damage": 0,
        "object_hp": new["objects"][oid].get("hp"),
        "linked_effects": linked,
        "secrets_revealed": secrets,
        "items_transferred": items,
        "noise": bool(branch.get("noise", False)),
        "sight_changed": sight_changed,
        "move_changed": sight_changed,
    }
    return result, new
