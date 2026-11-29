"""A small stand-in for worker C's exploration engine (#220), for the DM web tests (#224).

It has the same five-method surface as `srd2024.dm.web.ExplorationEngine` and is built
from the real `VisibilityService` and `objects.resolve_object`, so fog and object payloads
are the real ones. Exploration only: move (BFS over open tiles, up to 30 ft), interact,
wait; round-robin turns; AI seats wait. No combat. The tests use the real engine whenever
`srd2024.dm.exploration` is importable.
"""

from __future__ import annotations

import copy
from collections import deque
from typing import Any

from srd2024.dm import objects as objs
from srd2024.dm.contracts import EXPLORATION_MOVE_FT, player_object_result, tile_id
from srd2024.dm.module import engine_terrain
from srd2024.dm.visibility import VisibilityService
from srd2024.engine.character import compile_character
from srd2024.engine.dice import DeterministicRNG


class FakeEngine:
    def __init__(self, rules: Any) -> None:
        self.rules = rules

    # -- helpers
    def _tokens(self, st: dict[str, Any]) -> list[dict[str, Any]]:
        toks = []
        for p in st["party"]:
            toks.append({"id": p["id"], "pos": dict(st["positions"][p["id"]]), "side": "party", "name": p["name"], "hp": 10, "hp_max": 10})
        for c in st["module"].get("cast") or []:
            toks.append({"id": c["id"], "pos": dict(c["pos"]), "side": c.get("side", "neutral"), "name": c["name"], "hp": 7, "hp_max": 7})
        return toks

    def _vis_update(self, st: dict[str, Any], vis: VisibilityService) -> dict[str, Any]:
        d = vis.update(
            event_id=st["event_id"], turn=st["turn"], tokens=self._tokens(st), object_states=objs.blocking_states(st["module"], st["objects"])
        )
        st["visibility"] = vis.to_state()
        return d

    def _event(self, st: dict[str, Any], etype: str, actor: str | None, data: dict[str, Any]) -> dict[str, Any]:
        st["event_id"] += 1
        return {"event_id": st["event_id"], "turn": st["turn"], "mode": st["mode"], "type": etype, "actor_id": actor, "data": data}

    def _active(self, st: dict[str, Any]) -> str:
        return st["party"][st["active_index"] % len(st["party"])]["id"]

    # -- API
    def new_session(self, module: dict[str, Any], party: list[dict[str, Any]], seed: int) -> dict[str, Any]:
        lim = module["settings"]
        if not lim["min_party"] <= len(party) <= lim["max_party"]:
            raise ValueError("bad party size")
        prefabs = {p["id"]: p for p in module["prefabs"]}
        st: dict[str, Any] = {
            "module": copy.deepcopy(module),
            "mode": "exploration",
            "event_id": 0,
            "turn": 1,
            "active_index": 0,
            "party": [],
            "positions": {},
            "actors": {},
            "objects": objs.initial_object_state(module),
            "hooks": [],
            "rng": DeterministicRNG(seed=seed).to_dict(),
        }
        for i, s in enumerate(party):
            pf = prefabs[s["prefab_id"]]
            st["party"].append({"id": s["seat_id"], "prefab_id": pf["id"], "name": pf["name"], "seat": s["seat"]})
            st["positions"][s["seat_id"]] = dict(module["start"]["positions"][i])
            res = compile_character(pf["spec"], self.rules)
            st["actors"][s["seat_id"]] = objs.actor_from_combatant(res.get("statblock") or {}, s["seat_id"])
            st["objects"] = objs.give_starting_items(st["objects"], s["seat_id"], pf.get("items") or [])
        vis = VisibilityService(st["module"], [p["id"] for p in st["party"]])
        self._event(st, "session_started", None, {})
        self._vis_update(st, vis)
        return st

    def step(self, state: dict[str, Any], intent: dict[str, Any]) -> dict[str, Any]:
        st = copy.deepcopy(state)
        actor = intent.get("actor_id")
        if actor != self._active(st):
            return {"status": "invalid_intent", "error": f"it is {self._active(st)}'s turn", "state": state, "events": [], "hooks": [], "deltas": {}}
        vis = VisibilityService.from_state(st["module"], st["visibility"])
        hooks: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        t = intent["type"]
        if t == "move":
            dest = intent["to"]
            if not self._reachable(st, st["positions"][actor], dest):
                return {"status": "invalid_intent", "error": "no path there within 30 ft", "state": state, "events": [], "hooks": [], "deltas": {}}
            events.append(self._event(st, "moved", actor, {"from": st["positions"][actor], "to": dest, "cost_ft": 0}))
            st["positions"][actor] = dict(dest)
        elif t == "interact":
            rng = DeterministicRNG.from_dict(st["rng"]) if hasattr(DeterministicRNG, "from_dict") else DeterministicRNG(seed=st["event_id"] + 1)
            result, new_obj = objs.resolve_object(
                st["module"],
                st["objects"],
                intent["object"],
                actor=st["actors"][actor],
                actor_pos=st["positions"][actor],
                can_see=lambda pos: vis.can_see(actor, pos),
                budget={"action": 1, "movement_ft": 30},
                rng=rng,
                event_id=st["event_id"] + 1,
            )
            if objs.is_rejection(result):
                return {"status": "invalid_intent", "error": result["detail"], "rejection": result, "state": state, "events": [], "hooks": [], "deltas": {}}
            st["rng"] = rng.to_dict()
            st["objects"] = new_obj
            ev = self._event(st, "object_result", actor, {"result": result})
            result = {**result, "event_id": ev["event_id"]}
            events.append(ev)
            hooks.append({"hook": "object_used", "event_id": ev["event_id"], "scope": "party", "payload": {"result": player_object_result(result)}})
            for sid in result["secrets_revealed"]:
                hooks.append({"hook": "secret_revealed", "event_id": ev["event_id"], "scope": "party", "payload": {"secret_id": sid, "revealed_to": [actor], "source": "object", "source_id": result["object_id"]}})
            hooks.append({"hook": "object_used", "event_id": ev["event_id"], "scope": "dm", "payload": {"story": "DM ONLY"}})
        else:
            events.append(self._event(st, "waited", actor, {}))
        st["turn"] += 1
        st["active_index"] = (st["active_index"] + 1) % len(st["party"])
        deltas = self._vis_update(st, vis)
        st["hooks"].extend(hooks)
        return {"status": "ok", "error": None, "state": st, "events": events, "hooks": hooks, "deltas": deltas, "mode": st["mode"]}

    def _reachable(self, st: dict[str, Any], start: dict[str, int], dest: dict[str, int]) -> bool:
        terrain = engine_terrain(st["module"], objs.blocking_states(st["module"], st["objects"]))
        walls = {(int(w[0]) if isinstance(w, list) else int(w["x"]), int(w[1]) if isinstance(w, list) else int(w["y"])) for w in terrain.get("walls") or []}
        b = st["module"]["map"]["bounds"]
        goal = (dest["x"], dest["y"])
        if goal in walls or not (b["min_x"] <= goal[0] <= b["max_x"] and b["min_y"] <= goal[1] <= b["max_y"]):
            return False
        occupied = {tile_id(p) for k, p in st["positions"].items()} | {tile_id(c["pos"]) for c in st["module"].get("cast") or []}
        if tile_id(dest) in occupied and goal != (start["x"], start["y"]):
            return False
        q = deque([((start["x"], start["y"]), 0)])
        seen = {(start["x"], start["y"])}
        while q:
            (x, y), d = q.popleft()
            if (x, y) == goal:
                return True
            if d >= EXPLORATION_MOVE_FT:
                continue
            for dx in (-5, 0, 5):
                for dy in (-5, 0, 5):
                    n = (x + dx, y + dy)
                    if n in seen or n in walls or not (b["min_x"] <= n[0] <= b["max_x"] and b["min_y"] <= n[1] <= b["max_y"]):
                        continue
                    seen.add(n)
                    q.append((n, d + 5))
        return False

    def run_ai(self, state: dict[str, Any], max_steps: int) -> dict[str, Any]:
        results = []
        for _ in range(max_steps):
            actor = self._active(state)
            seat = next(p for p in state["party"] if p["id"] == actor)
            if seat["seat"] == "human":
                break
            res = self.step(state, {"type": "wait", "actor_id": actor})
            results.append(res)
            state = res["state"]
        return {"state": state, "results": results, "steps": len(results), "stopped": "human_turn"}

    def player_view(self, state: dict[str, Any], viewer_id: str) -> dict[str, Any]:
        vis = VisibilityService.from_state(state["module"], state["visibility"])
        return {
            "viewer_id": viewer_id,
            "event_id": state["event_id"],
            "mode": state["mode"],
            "map": vis.snapshot(viewer_id),
            "party": [{"id": p["id"], "name": p["name"], "hp": 10, "hp_max": 10, "temp_hp": 0, "conditions": [], "down": False, "dead": False, "seat": p["seat"]} for p in state["party"]],
            "room_id": None,
            "known_secrets": list(state["objects"].get("secrets_revealed") or []),
            "open_choice": None,
            "hooks": [h for h in state["hooks"] if h["scope"] == "party"][-20:],
            "active_actor_id": self._active(state),
        }

    def table_view(self, state: dict[str, Any]) -> dict[str, Any]:
        vis = VisibilityService.from_state(state["module"], state["visibility"])
        pv = self.player_view(state, state["party"][0]["id"])
        return {"event_id": state["event_id"], "mode": state["mode"], "map": vis.table_snapshot(), "party": pv["party"]}
