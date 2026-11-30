"""Deterministic DM loop driver (#237): arc stages, choices, crisis decisions, run outcome.

The director replaces `dm_stub` when `DMGame(dm_stub=False)`. Its state is one JSON-safe
dict kept apart from the engine state. It rolls nothing, calls no model, and changes engine
state only through the engine's own `step`, `run_ai` and `emit_dm_hook`, so every committed
step is in the session log and `replay_exploration` reproduces it.

Rules (module v1 authors no stage conditions, so these are fixed):

- Arc: only stages the module declares, forward only, each at most once. `complication`:
  a room other than the start room was entered, or an encounter started. `choice`: a module
  choice was opened. `resolved`: the engine ended the session with a story resolution (not
  a retreat or a lost fight). A stage whose fact never happened is skipped, not faked. The
  hook's `reason` is the target stage id, never anything else.
- Choice: opens while a conscious member holds its room, after MIN_ROUNDS there if every
  secret it would force out is already revealed, else after DWELL_ROUNDS. Fallback: after
  STALL_ROUNDS (HUMAN_STALL_ROUNDS with a human up) without progress, the first unanswered
  choice opens anywhere. Progress only counts facts that never reverse, so this is bounded.
  Human seats answer (AI seats only answer a prompt that names them or no one); if none of
  the named seats is up, the prompt is sent again, to anyone who still can answer.
- Crisis: an ally's death, or becoming near-wipe, opens one decision once the combat round
  ends (at once outside combat). Play pauses until it is answered.
- Retreat uses engine `move` and `retreat` intents over tiles the seat knows. The engine
  refuses retreat in combat, so an order waits for the fight to end. Carrying is deferred.
- With no human up, AI seats follow a human who escaped; a party that can neither choose
  nor leave ends as `gave_up` (cause `stalled`). That ending, like `give_up`, is DM-layer
  only: it writes nothing to the engine.
"""

from __future__ import annotations

import copy
from typing import Any

from .ai_players import _known_grid, _path, _xy
from .contracts import EXPLORATION_MOVE_FT
from .exploration import active_actor
from .module import room_of

STAGES = ("setup", "complication", "choice", "resolved")
MIN_ROUNDS = 1
DWELL_ROUNDS = 6
STALL_ROUNDS = 12
HUMAN_STALL_ROUNDS = 30
NEAR_WIPE_HP_PCT = 25  # v1 modules have no field for this
IN_DANGER_HP_PCT = 50
MAX_SETTLE_STEPS = 3000


class DecisionError(ValueError):
    """A refused decision. `status` is the HTTP status; the text is player-safe."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Facts derived from engine state
# ---------------------------------------------------------------------------


def _rec(state: dict[str, Any], pid: str) -> dict[str, Any]:
    cs = (state.get("combat") or {}).get("state") if state.get("mode") == "combat" else None
    return ((cs or {}).get("combatants") or {}).get(pid) or state["carryover"][pid]


def _lost_fight(state: dict[str, Any]) -> bool:
    return any(v in ("lost", "timeout") for v in state["encounters"].values())


def character_status(state: dict[str, Any], pid: str) -> str:
    """up, dying, stable, dead or escaped. A win stabilises the living (dungeon carryover
    rules), so 0 HP outside a fight is stable unless the fight was lost."""
    rec = _rec(state, pid)
    if not rec.get("alive"):
        return "dead"
    if pid in state["departed"]:
        return "escaped"
    if int(rec.get("hp", 0)) > 0:
        return "up"
    saves = int((rec.get("death_saves") or {}).get("successes", 0))
    return "dying" if (state["mode"] == "combat" or _lost_fight(state)) and saves < 3 else "stable"


def statuses(state: dict[str, Any]) -> dict[str, str]:
    return {p["id"]: character_status(state, p["id"]) for p in state["party"]}


def party_status(state: dict[str, Any]) -> str:
    """healthy, in_danger, near_wipe or wiped."""
    st = statuses(state)
    up = [p for p, s in st.items() if s == "up"]
    down = [p for p, s in st.items() if s in ("dying", "stable", "dead")]
    if not up and "escaped" not in st.values():
        return "wiped"

    def below(pid: str, pct: int) -> bool:
        rec = _rec(state, pid)
        return int(rec["hp"]) * 100 <= int(rec["hp_max"]) * pct

    if down and len(down) * 2 >= len(st) or up and all(below(p, NEAR_WIPE_HP_PCT) for p in up):
        return "near_wipe"
    return "in_danger" if down or any(below(p, IN_DANGER_HP_PCT) for p in up) else "healthy"


def _up(state: dict[str, Any]) -> list[str]:
    return [p for p, s in statuses(state).items() if s == "up"]


def _humans(state: dict[str, Any]) -> list[str]:
    return [p["id"] for p in state["party"] if p["seat"] == "human"]


def _exits(state: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for r in state["module"]["rooms"] for e in r.get("exits") or [] if e.get("leaves_module")]


def _round(state: dict[str, Any]) -> list[Any] | None:
    cb = state.get("combat") if state["mode"] == "combat" else None
    return [cb["encounter_id"], int(cb["state"]["round"])] if cb else None


# ---------------------------------------------------------------------------
# Director state
# ---------------------------------------------------------------------------


def new_director(state: dict[str, Any]) -> dict[str, Any]:
    start = (state["module"].get("arc") or {}).get("start_stage")
    return {
        "stage": start,
        "stages_seen": [start],
        "refused": [],  # emits the engine refused, never retried
        "room_since": {},  # choice id -> turn the current stay in its room began
        "progress": None,
        "progress_turn": 0,
        "seen_round": None,
        "pending": {},  # trigger key -> the combat round it happened in, or None
        "used": [],  # ally_dead triggers already offered
        "near_wipe_armed": True,
        "decision": None,
        "decisions": [],
        "retreat": None,
        "retreat_failed": False,
        "outcome": None,
    }


def _track(dm: dict[str, Any], state: dict[str, Any]) -> None:
    """Record facts after one committed step. Running it twice on one state changes nothing."""
    turn, module = int(state["turn"]), state["module"]
    up = _up(state)
    held = {room_of(module, state["positions"][p]) for p in up}
    if state["mode"] == "exploration":
        for ch in module.get("choices") or []:
            if ch.get("room") in held:
                dm["room_since"].setdefault(ch["id"], turn)
            else:  # walking back in starts the wait again
                dm["room_since"].pop(ch["id"], None)
    progress = [
        len(state["rooms_visited"]),
        len(state["secrets"]),
        sum(v != "pending" for v in state["encounters"].values()),
        len(state["choices"]),
        sum(c["status"] == "answered" for c in state["choices"].values()),
        len(state["departed"]),
    ]
    if progress != dm["progress"]:
        dm["progress"], dm["progress_turn"] = progress, turn
    # A trigger found in the step that crossed a round boundary belongs to the old round.
    now, before = _round(state), dm["seen_round"]
    mark = before if now and before and before[0] == now[0] else now
    for pid, s in statuses(state).items():
        if s == "dead" and f"ally_dead:{pid}" not in dm["used"]:
            dm["pending"].setdefault(f"ally_dead:{pid}", mark)
    if party_status(state) != "near_wipe":
        dm["pending"].pop("near_wipe", None)
        dm["near_wipe_armed"] = True
    elif dm["near_wipe_armed"]:
        dm["pending"].setdefault("near_wipe", mark)
    dm["seen_round"] = now


def _arc_due(dm: dict[str, Any], state: dict[str, Any]) -> dict[str, Any] | None:
    arc = state["module"].get("arc") or {}
    declared = {s["id"] for s in arc.get("stages") or []}
    rank = STAGES.index(dm["stage"]) if dm["stage"] in STAGES else -1
    start_room = state["module"]["start"]["room"]
    facts = {
        "complication": any(r != start_room for r in state["rooms_visited"]) or any(v != "pending" for v in state["encounters"].values()),
        "choice": bool(state["choices"]),
        "resolved": state["mode"] == "ended" and _engine_outcome(state) == "resolved",
    }
    for i, stage in enumerate(STAGES):
        if i > rank and stage in declared and facts.get(stage) and stage not in dm["stages_seen"]:
            payload = {"arc_id": arc["id"], "from_stage": dm["stage"], "to_stage": stage, "reason": stage}
            return {"hook": "arc_stage_changed", "scope": "party", "payload": payload}
    return None


def _stalled(dm: dict[str, Any], state: dict[str, Any]) -> bool:
    up = _up(state)
    limit = HUMAN_STALL_ROUNDS if set(up) & set(_humans(state)) else STALL_ROUNDS
    return state["mode"] == "exploration" and int(state["turn"]) - dm["progress_turn"] >= limit * max(1, len(up))


def _choice_due(dm: dict[str, Any], state: dict[str, Any], engine: Any) -> dict[str, Any] | None:
    up, humans, module = _up(state), _humans(state), state["module"]
    if state["mode"] != "exploration" or not up:
        return None

    def prompt(cid: str) -> dict[str, Any]:
        emit = engine.choice_prompt_emit(module, cid)
        emit["payload"]["for_actor_ids"] = humans if set(humans) & set(up) else []
        return emit

    open_id = state["open_choice"]
    if open_id:
        allowed = state["choices"][open_id].get("for_actor_ids")
        return prompt(open_id) if allowed and not set(allowed) & set(up) and open_id not in dm["refused"] else None
    todo = [c for c in module.get("choices") or [] if c["id"] not in state["choices"] and c["id"] not in dm["refused"]]
    held = {room_of(module, state["positions"][p]) for p in up}
    for ch in todo:
        if ch.get("room") not in held:
            continue
        waited = int(state["turn"]) - dm["room_since"].get(ch["id"], int(state["turn"]))
        forced = [s["id"] for s in module.get("secrets") or [] if (s.get("fallback") or {}).get("choice") == ch["id"]]
        found = bool(forced) and all(s in state["secrets"] for s in forced)
        if waited >= (MIN_ROUNDS if found else DWELL_ROUNDS) * len(up):
            return prompt(ch["id"])
    return prompt(todo[0]["id"]) if todo and _stalled(dm, state) else None


def _engine_outcome(state: dict[str, Any]) -> str:
    """Run outcome for a session the engine ended. A combat timeout is an engine defeat too."""
    outcome = (state.get("resolution") or {}).get("outcome")
    if outcome == "retreat":
        return "retreated"
    return "wiped" if outcome == "defeat" and _lost_fight(state) else "resolved"


def _finish(dm: dict[str, Any], state: dict[str, Any], outcome: str, cause: str) -> None:
    st = statuses(state)
    dm["decision"] = dm["retreat"] = None
    dm["outcome"] = {
        "outcome": outcome,
        "cause": cause,  # engine, give_up, stalled or party_down
        "resolution_id": (state.get("resolution") or {}).get("resolution_id"),
        "arc_stage": dm["stage"],
        "secrets_revealed": sorted(state["secrets"]),
        "fallen": [p for p, s in st.items() if s == "dead"],
        "left_behind": [p for p, s in st.items() if s in ("dying", "stable")] if outcome == "retreated" else [],
    }


def _due(dm: dict[str, Any], state: dict[str, Any], engine: Any) -> tuple[str, Any] | None:
    """The next thing the director must do before anyone acts, or None."""
    if dm["outcome"] or dm["decision"]:
        return None
    if emit := _arc_due(dm, state):
        return "emit", emit
    if state["mode"] == "ended":
        return "finish", (_engine_outcome(state), "engine")
    up, humans = _up(state), _humans(state)
    if not up:  # in combat the engine is still rolling death saves and will end the fight itself
        return ("finish", ("retreated" if state["departed"] else "wiped", "party_down")) if state["mode"] == "exploration" else None
    now = _round(state)
    if dm["pending"] and any(now is None or mark is None or mark != now for mark in dm["pending"].values()):
        return "decide", sorted(dm["pending"])
    if emit := _choice_due(dm, state, engine):
        return "emit", emit
    if state["mode"] == "exploration" and not dm["retreat"] and not set(humans) & set(up):
        stalled = _stalled(dm, state)
        if not dm["retreat_failed"] and _exits(state) and (stalled or set(humans) & set(state["departed"])):
            return "order_retreat", "stalled" if stalled else "followed"
        if stalled:
            return "finish", ("gave_up", "stalled")
    return None


def _open_decision(dm: dict[str, Any], state: dict[str, Any], keys: list[str]) -> None:
    dm["pending"] = {}
    dm["used"] += [k for k in keys if k != "near_wipe"]
    if "near_wipe" in keys:
        dm["near_wipe_armed"] = False
    humans = _humans(state)
    decision = {
        "id": f"crisis-{len(dm['decisions']) + 1}",
        "triggers": [{"kind": k.split(":")[0], "actor_id": k.split(":")[1] if ":" in k else None} for k in keys],
        "options": ["continue", *(["retreat"] if _exits(state) else []), "give_up"],
        # AI seats defer. With no human up, every human seat speaks for the party.
        "voters": [p for p in humans if p in _up(state)] or humans,
        "votes": {},
    }
    if humans:
        dm["decision"] = decision
    else:  # AI votes are deferred, so a headless party is never asked and plays on
        dm["decisions"].append({**decision, "result": "not_asked"})


def _pump(dm: dict[str, Any], state: dict[str, Any], engine: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    results: list[dict[str, Any]] = []
    _track(dm, state)
    while act := _due(dm, state, engine):
        kind, arg = act
        if kind == "finish":
            _finish(dm, state, *arg)
        elif kind == "decide":
            _open_decision(dm, state, arg)
        elif kind == "order_retreat":
            dm["retreat"] = {"cause": arg, "blocked": 0}
        else:
            res = engine.emit_dm_hook(state, arg)
            if res["status"] == "ok":
                state = res["state"]
                results.append(res)
            if arg["hook"] == "arc_stage_changed":  # a refused emit still moves the DM-layer stage on
                dm["stage"] = arg["payload"]["to_stage"]
                dm["stages_seen"].append(dm["stage"])
            elif res["status"] != "ok":
                dm["refused"].append(arg["payload"]["choice_id"])
            _track(dm, state)
    return state, results


# ---------------------------------------------------------------------------
# Retreat and the settle loop
# ---------------------------------------------------------------------------


def _withdraw(state: dict[str, Any], engine: Any, pid: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """(intent, step result) of `pid`'s next step out, planned over tiles it knows only.
    `engine.step` is pure, so a step the caller doesn't keep was never taken."""
    view = engine.player_view(state, pid)
    me = next((t for t in view["map"]["tokens"] if t["id"] == pid), None)
    if me is None:
        return None
    here, (_, open_, _bounds) = _xy(me["pos"]), _known_grid(view)
    blocked = {_xy(t["pos"]) for t in view["map"]["tokens"] if t["id"] != pid}
    for ex in _exits(state):
        path = _path(here, {_xy(ex["pos"])} - blocked, open_ | {here}, blocked)
        if not path:
            continue
        reach = min(len(path) - 1, EXPLORATION_MOVE_FT // 5)
        intents: list[dict[str, Any]] = [{"type": "retreat", "actor_id": pid, "exit_id": ex["id"]}] if reach == len(path) - 1 else []
        intents += [{"type": "move", "actor_id": pid, "to": {"x": path[n][0], "y": path[n][1]}} for n in range(reach, 0, -1)]
        for intent in intents:
            res = engine.step(state, intent)
            if res["status"] == "ok":
                return intent, res
    return None


def settle(
    dm: dict[str, Any], state: dict[str, Any], engine: Any, batch: int = 200
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Run the director and AI seats until a human must act or decide, or the run is over.

    Returns new (director state, engine state, step results, {steps, stopped}); inputs are
    untouched. An all-AI party plays to a run outcome. AI steps are pure, so a batch is cut
    at the first step after which the director has something to do; the rest is dropped.
    """
    dm = copy.deepcopy(dm)
    results: list[dict[str, Any]] = []
    steps = 0
    while True:
        state, emitted = _pump(dm, state, engine)
        results += emitted
        if dm["outcome"] or dm["decision"]:
            return dm, state, results, {"steps": steps, "stopped": "ended" if dm["outcome"] else "decision"}
        actor = active_actor(state)
        if actor in _humans(state):
            return dm, state, results, {"steps": steps, "stopped": "human_turn"}
        run: list[dict[str, Any]] = []
        if steps < MAX_SETTLE_STEPS:
            if dm["retreat"] and state["mode"] == "exploration":
                out = _withdraw(state, engine, str(actor))
                run = [out[1] if out else engine.step(state, {"type": "wait", "actor_id": actor})]
                dm["retreat"]["blocked"] = 0 if out else dm["retreat"]["blocked"] + 1
                if dm["retreat"]["blocked"] > 3 * len(state["party"]):
                    dm["retreat"], dm["retreat_failed"] = None, True
            else:
                run = engine.run_ai(state, max(1, int(batch))).get("results") or []
        if not run or run[0]["status"] != "ok":
            _finish(dm, state, "gave_up", "stalled")
            continue
        for res in run:
            state = res["state"]
            results.append(res)
            steps += 1
            _track(dm, state)
            if _due(dm, state, engine):
                break


# ---------------------------------------------------------------------------
# Decisions and the player-safe view
# ---------------------------------------------------------------------------


def decide(dm: dict[str, Any], state: dict[str, Any], viewer: str, decision_id: Any, option: Any) -> dict[str, Any]:
    """Apply one human seat's answer and return the new director state. Never touches the
    engine. `viewer` must already be an authenticated human seat. Any human may give up at
    any time. Otherwise the majority of voters decides, and a tie means retreat."""
    if option not in ("continue", "retreat", "give_up"):
        raise DecisionError(400, "'option' must be continue, retreat or give_up.")
    if decision_id is not None and (not isinstance(decision_id, str) or len(decision_id) > 64):
        raise DecisionError(400, "'decision_id' must be a short id string or null.")
    if viewer not in _humans(state):
        raise DecisionError(403, "That viewer is not a human seat at this table.")
    if dm["outcome"]:
        raise DecisionError(409, "The run is over.")
    dm = copy.deepcopy(dm)
    d = dm["decision"]
    if (decision_id is not None or option != "give_up") and (d is None or d["id"] != decision_id):
        raise DecisionError(409, "That decision isn't open.")
    if option == "give_up":
        if d:
            dm["decisions"].append({**d, "result": "give_up"})
        _finish(dm, state, "gave_up", "give_up")
        return dm
    if option not in d["options"]:
        raise DecisionError(400, "That option isn't available.")
    if viewer not in d["voters"]:
        raise DecisionError(403, "This decision isn't yours to make.")
    if viewer in d["votes"]:
        raise DecisionError(409, "You already answered.")
    d["votes"][viewer] = option
    counts = {o: sum(v == o for v in d["votes"].values()) * 2 for o in ("continue", "retreat")}
    n = len(d["voters"])
    result = "continue" if counts["continue"] > n else "retreat" if counts["retreat"] >= n else None
    if result:
        dm["decisions"].append({**d, "result": result})
        dm["decision"] = None
        dm["retreat"] = {"cause": "decision", "blocked": 0} if result == "retreat" else None
    return dm


def player_state(dm: dict[str, Any], state: dict[str, Any], viewer: str, engine: Any) -> dict[str, Any]:
    """What one human seat may see. Ids are party members, declared stages, exits the seat
    has seen and secrets it knows. Other seats' votes and the director's counters stay here."""
    d, outcome, retreat = dm["decision"], copy.deepcopy(dm["outcome"]), None
    if d:
        d = {
            "id": d["id"],
            "triggers": copy.deepcopy(d["triggers"]),
            "options": list(d["options"]),
            "can_answer": viewer in d["voters"] and viewer not in d["votes"],
            "waiting_on": [p for p in d["voters"] if p not in d["votes"]],
        }
    if outcome:
        outcome["secrets_revealed"] = [s for s in outcome["secrets_revealed"] if viewer in state["secrets"][s]["revealed_to"]]
    if dm["retreat"]:
        mine = not d and state["mode"] == "exploration" and active_actor(state) == viewer
        out = _withdraw(state, engine, viewer) if mine else None
        retreat = {"can_leave_now": state["mode"] == "exploration", "next_intent": out[0] if out else None}
    return {
        "arc_stage": dm["stage"],
        "party_status": party_status(state),
        "characters": [{"id": p, "status": s} for p, s in statuses(state).items()],
        "decision": d,
        "retreat": retreat,
        "outcome": outcome,
    }


__all__ = [
    "DecisionError",
    "STAGES",
    "character_status",
    "decide",
    "new_director",
    "party_status",
    "player_state",
    "settle",
    "statuses",
]
