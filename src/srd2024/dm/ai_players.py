"""Heuristic AI seats for AI DM sessions (#220, WP3).

A party seat is `seat: "human"` or `seat: "ai"`. AI seats take `policy: "heuristic"` (the
default). Any other policy, "llm" included, is refused: this module makes no model calls.

Exploration decisions read ONLY the seat's own `PlayerView` (`choose_exploration_intent`),
so an AI seat knows exactly what that player would know. In order of preference it:

1. answers an open choice it may answer with the first option;
2. uses a visible object that has an available action (never an undo action such as
   close or push), walking next to it first; it also walks back to a remembered object
   that a party-scoped `object_used` hook says changed out of sight;
3. walks toward the nearest frontier tile (a known open tile next to an unknown tile),
   up to EXPLORATION_MOVE_FT per turn, pathing over tiles it knows are open;
4. waits.

Combat reuses `arena.agents.HeuristicTacticalDriver` through `arena.runner.build_observation`.
That observation is built from the full combat state (the runner's partial-observability
rules apply: no exact enemy HP or AC), not from the PlayerView. Acceptable for v1 combat.
"""

from __future__ import annotations

import copy
import heapq
from typing import Any

from srd2024.engine.store import RulesStore

from .contracts import EXPLORATION_MOVE_FT

DEFAULT_POLICY = "heuristic"
POLICIES = ("heuristic",)
UNDO_ACTIONS = frozenset({"close", "push", "lock", "bar"})
MAX_COMBAT_ACTIONS_PER_TURN = 8


class PolicyError(ValueError):
    """An AI seat asked for a policy this build does not run."""


def validate_policy(policy: Any) -> str:
    if policy is None:
        return DEFAULT_POLICY
    if policy not in POLICIES:
        raise PolicyError(f"AI seat policy {policy!r} is not supported; only {POLICIES} (no LLM seats in v1)")
    return str(policy)


# ---------------------------------------------------------------------------
# Exploration (PlayerView only)
# ---------------------------------------------------------------------------


def _xy(pos: dict[str, Any]) -> tuple[int, int]:
    return int(pos["x"]), int(pos["y"])


def _known_grid(view: dict[str, Any]) -> tuple[set[tuple[int, int]], set[tuple[int, int]], dict[str, int]]:
    m = view["map"]
    known = {_xy(t["pos"]) for t in m["tiles"]}
    open_ = {_xy(t["pos"]) for t in m["tiles"] if not t["blocks_move"]}
    return known, open_, m["bounds"]


def _path(start: tuple[int, int], goals: set[tuple[int, int]], open_: set[tuple[int, int]], blocked: set[tuple[int, int]]) -> list[tuple[int, int]] | None:
    heap = [(0, start)]
    prev: dict[tuple[int, int], tuple[int, int] | None] = {start: None}
    dist = {start: 0}
    while heap:
        d, cur = heapq.heappop(heap)
        if cur in goals:
            out = []
            n: tuple[int, int] | None = cur
            while n is not None:
                out.append(n)
                n = prev[n]
            return out[::-1]
        if d > dist[cur]:
            continue
        for dx in (-5, 0, 5):
            for dy in (-5, 0, 5):
                if dx == dy == 0:
                    continue
                nxt = (cur[0] + dx, cur[1] + dy)
                if nxt not in open_ or nxt in blocked:
                    continue
                if dx and dy and ((cur[0] + dx, cur[1]) not in open_ or (cur[0], cur[1] + dy) not in open_):
                    continue
                if d + 5 < dist.get(nxt, 1 << 30):
                    dist[nxt] = d + 5
                    prev[nxt] = cur
                    heapq.heappush(heap, (d + 5, nxt))
    return None


def _move_along(viewer_id: str, path: list[tuple[int, int]]) -> dict[str, Any] | None:
    if len(path) < 2:
        return None
    hop = path[min(len(path) - 1, EXPLORATION_MOVE_FT // 5)]
    return {"type": "move", "actor_id": viewer_id, "to": {"x": hop[0], "y": hop[1]}}


def candidate_exploration_intents(view: dict[str, Any], viewer_id: str) -> list[dict[str, Any]]:
    """Ordered intents an AI seat would try this turn, from its PlayerView alone. Ends with wait."""
    out: list[dict[str, Any]] = []
    ch = view.get("open_choice")
    if ch and (not ch.get("for_actor_ids") or viewer_id in ch["for_actor_ids"]) and ch.get("options"):
        out.append({"type": "choose", "actor_id": viewer_id, "choice_id": ch["choice_id"], "option_id": ch["options"][0]["id"]})
    me = next((t for t in view["map"]["tokens"] if t["id"] == viewer_id), None)
    if me is None:
        return out + [{"type": "wait", "actor_id": viewer_id}]
    here = _xy(me["pos"])
    known, open_, bounds = _known_grid(view)
    blocked = {_xy(t["pos"]) for t in view["map"]["tokens"] if t["id"] != viewer_id}
    open_.add(here)
    visible = {k for k, v in view["map"]["visibility"].items() if v == "visible"}
    # Objects the party heard change out of sight (object_used hooks name the new state).
    heard: dict[str, str] = {}
    for h in view.get("hooks") or []:
        res = (h.get("payload") or {}).get("result") if h.get("hook") == "object_used" else None
        if isinstance(res, dict):
            heard[str(res.get("object_id"))] = str(res.get("state_after"))
            for le in res.get("linked_effects") or []:
                heard[str(le.get("object_id"))] = str(le.get("state_after"))
    for obj in view["map"]["objects"]:
        in_view = f"{obj['pos']['x']},{obj['pos']['y']}" in visible
        acts = [a for a in obj.get("actions") or [] if a not in UNDO_ACTIONS]
        stale = not in_view and obj["id"] in heard and heard[obj["id"]] != obj.get("state")
        if not stale and (not acts or not in_view):
            continue
        op = _xy(obj["pos"])
        if in_view and max(abs(op[0] - here[0]), abs(op[1] - here[1])) <= 5:
            for a in acts:
                out.append({"type": "interact", "actor_id": viewer_id, "object": {"actor_id": viewer_id, "object_id": obj["id"], "action": a}})
        else:
            adj = {(op[0] + dx, op[1] + dy) for dx in (-5, 0, 5) for dy in (-5, 0, 5) if dx or dy}
            p = _path(here, adj & open_ - blocked, open_, blocked)
            mv = _move_along(viewer_id, p) if p else None
            if mv:
                out.append(mv)
    # Frontier: known open tiles with an unknown in-bounds orthogonal neighbour.
    frontier = set()
    for x, y in open_:
        for dx, dy in ((-5, 0), (5, 0), (0, -5), (0, 5)):  # orthogonal: always seeable once there
            n = (x + dx, y + dy)
            if (bounds["min_x"] <= n[0] <= bounds["max_x"] and bounds["min_y"] <= n[1] <= bounds["max_y"]) and n not in known:
                frontier.add((x, y))
    frontier.discard(here)
    p = _path(here, frontier - blocked, open_, blocked) if frontier else None
    mv = _move_along(viewer_id, p) if p else None
    if mv:
        out.append(mv)
    out.append({"type": "wait", "actor_id": viewer_id})
    return out


def choose_exploration_intent(player_view: dict[str, Any], viewer_id: str) -> dict[str, Any]:
    """The first-choice exploration intent for an AI seat, from its own PlayerView only."""
    return candidate_exploration_intents(player_view, viewer_id)[0]


# ---------------------------------------------------------------------------
# Combat (arena heuristic driver)
# ---------------------------------------------------------------------------


def choose_combat_intent(state: dict[str, Any], rules: RulesStore, driver: Any = None) -> dict[str, Any]:
    """Heuristic combat intent for the active combatant. Reads the combat state (see module doc)."""
    from srd2024.arena.agents import HeuristicTacticalDriver
    from srd2024.arena.runner import build_observation

    drv = driver or HeuristicTacticalDriver(rules)
    cs = state["combat"]["state"]
    active = cs["turn_order"][int(cs["active_index"]) % len(cs["turn_order"])]
    scen = {"id": state["combat"]["encounter_id"], "name": state["module"]["title"], "description": ""}
    obs = build_observation(cs, active, scen, {"party": [], "enemy": []}, [], {}, rules)
    decision = drv.decide(obs)
    intent = getattr(decision, "intent", None)
    if not isinstance(intent, dict) or not intent.get("type"):
        return {"type": "end_turn", "actor_id": active}
    intent = copy.deepcopy(intent)
    intent.setdefault("actor_id", active)
    return intent


def _seat(state: dict[str, Any], pid: str) -> dict[str, Any] | None:
    return next((p for p in state["party"] if p["id"] == pid), None)


def run_ai_turns(state: dict[str, Any], rules: RulesStore, max_steps: int = 200, *, combat_only: bool = False) -> dict[str, Any]:
    """Step AI seats (and every enemy in combat) until a human seat is up, the session ends,
    or `max_steps` steps were committed. With `combat_only`, also stop once the party is back
    in exploration. Returns the final state and every step result."""
    from srd2024.arena.agents import HeuristicTacticalDriver

    from .exploration import active_actor, player_view, step_exploration

    driver = HeuristicTacticalDriver(rules)
    results: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    hooks: list[dict[str, Any]] = []
    per_turn: dict[tuple[int, str], int] = {}
    stopped = "max_steps"
    for _ in range(max(0, int(max_steps))):
        mode = state.get("mode")
        if mode == "ended":
            stopped = "ended"
            break
        if combat_only and mode != "combat":
            stopped = "exploration"
            break
        actor = active_actor(state)
        seat = _seat(state, actor) if actor else None
        if seat is not None and seat["seat"] == "human":
            stopped = "human_turn"
            break
        res = None
        if mode == "exploration":
            for intent in candidate_exploration_intents(player_view(state, actor), actor):
                res = step_exploration(state, intent, rules)
                if res["status"] == "ok":
                    break
        else:
            rnd = int(state["combat"]["state"]["round"])
            key = (rnd, actor)
            per_turn[key] = per_turn.get(key, 0) + 1
            intent = choose_combat_intent(state, rules, driver) if per_turn[key] <= MAX_COMBAT_ACTIONS_PER_TURN else {"type": "end_turn", "actor_id": actor}
            res = step_exploration(state, intent, rules)
            if res["status"] != "ok":
                res = step_exploration(state, {"type": "end_turn", "actor_id": actor}, rules)
        if res is None or res["status"] != "ok":
            stopped = "stuck"
            break
        results.append(res)
        events.extend(res["events"])
        hooks.extend(res["hooks"])
        state = res["state"]
    else:
        stopped = "ended" if state.get("mode") == "ended" else "max_steps"
    return {"state": state, "results": results, "events": events, "hooks": hooks, "steps": len(results), "stopped": stopped}


__all__ = [
    "DEFAULT_POLICY",
    "POLICIES",
    "PolicyError",
    "validate_policy",
    "candidate_exploration_intents",
    "choose_exploration_intent",
    "choose_combat_intent",
    "run_ai_turns",
]
