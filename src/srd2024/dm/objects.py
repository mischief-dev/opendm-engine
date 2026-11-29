"""Interactive objects for AI DM modules (WP2, #223): doors, levers and containers.

The engine side resolves every object action. The narrator can only describe the
`ObjectResult` this module returns; it never changes object state.

Object state is plain JSON (see `initial_object_state`)::

    {"objects": {oid: {"state": str, "hp": int | None, "uses": {action_id: int}}},
     "secrets_revealed": [secret ids, in reveal order],
     "items": {holder_id: [item ids]}}   # holders are object ids and actor ids

`resolve_object` is pure: it deep-copies the state, validates the intent in a fixed
order (see `REJECTION_ORDER`), and only then draws from the passed RNG, in a fixed
order, so a replay with the same seed gives the same result. A rejection never draws.

v1 rules and choices (documented in skills/srd-2024/SKILL.md, "AI DM objects"):

- Checks roll d20 + ability modifier, plus the proficiency bonus when the actor is
  proficient in the check's skill or in the action's tool. The engine has no tool
  proficiencies, so `actor_from_combatant` gives Thieves' Tools proficiency to rogues
  only; anyone else holding the tools rolls the ability alone. There is no natural 20
  auto-success (these are ability checks).
- `resolve: damage` rolls the action's dice + the ability modifier (minimum 1). There
  is no attack roll against the object's AC in v1. Damage below `damage_threshold`
  does nothing. At 0 HP the object moves to `on_break`. A hit that deals damage takes
  the `on_success` branch (noise); a hit stopped by the threshold takes `on_failure`.
- Every resolved attempt, success or failure, uses one of a limited action's uses.
- Links fire only on success, and only when the target's state is in the link's
  `from_states` (any state when that list is empty). A link to a hidden object still
  changes its state, but it is left out of `linked_effects` so the result stays
  player-safe; its sight and move changes still count.
- An object action during combat is rejected with `in_combat` (v1 is exploration only).
"""

from __future__ import annotations

import copy
from typing import Any, Callable

from srd2024.dm.contracts import ObjectIntent, ObjectRejection, ObjectResult, ObjectView
from srd2024.dm.module import V1_RESOLVED_KINDS, object_state_flags
from srd2024.engine.dice import DeterministicRNG, parse_dice_expr, roll_dice_expr

REACH_FT = 5
ID_ECHO_MAX = 64  # rejections echo at most this many characters of the requested ids

REJECTION_ORDER: tuple[str, ...] = (
    "not_your_turn",  # the intent's actor_id is not the acting actor
    "unknown_object",
    "not_visible",
    "out_of_reach",
    "bad_action",
    "barred",
    "locked",
    "wrong_state",
    "missing_tool",
    "no_uses_left",
    "insufficient_actions",
    "in_combat",
)

_DETAIL = {
    "not_your_turn": "That isn't your character to act with.",
    "unknown_object": "There's nothing like that here.",
    "not_visible": "You can't see that from where you stand.",
    "out_of_reach": "That's out of reach. Move next to it first.",
    "bad_action": "You can't do that with it.",
    "barred": "It won't move. Something bars it.",
    "locked": "It's locked.",
    "wrong_state": "That won't work on it right now.",
    "missing_tool": "You need the right tool for that.",
    "no_uses_left": "That can't be done again.",
    "insufficient_actions": "You don't have the action to spare this turn.",
    "in_combat": "There's no time for that during combat.",
}

_SKILL_ABILITY = {
    "athletics": "str",
    "acrobatics": "dex",
    "sleight_of_hand": "dex",
    "stealth": "dex",
    "arcana": "int",
    "history": "int",
    "investigation": "int",
    "nature": "int",
    "religion": "int",
    "animal_handling": "wis",
    "insight": "wis",
    "medicine": "wis",
    "perception": "wis",
    "survival": "wis",
    "deception": "cha",
    "intimidation": "cha",
    "performance": "cha",
    "persuasion": "cha",
}
_ABILITIES = ("str", "dex", "con", "int", "wis", "cha")
THIEVES_TOOLS = "thieves-tools"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _mod(score: Any) -> int:
    return (int(score) - 10) // 2 if _is_int(score) else 0


def _slug(v: Any) -> str:
    """Normalise a skill or tool slug: `sleight-of-hand` and `skills:sleight_of_hand`
    both become `sleight_of_hand`."""
    s = str(v).strip().lower()
    if ":" in s:
        s = s.split(":", 1)[1]
    return s.replace("-", "_").replace(" ", "_").replace("'", "")


def _pos_dict(raw: Any) -> dict[str, int] | None:
    if isinstance(raw, dict) and _is_int(raw.get("x")) and _is_int(raw.get("y")):
        return {"x": int(raw["x"]), "y": int(raw["y"])}
    if isinstance(raw, (list, tuple)) and len(raw) == 2 and all(_is_int(v) for v in raw):
        return {"x": int(raw[0]), "y": int(raw[1])}
    return None


def _objects_by_id(module: dict[str, Any]) -> dict[str, dict[str, Any]]:
    objs = module.get("objects") if isinstance(module, dict) else None
    return {o["id"]: o for o in objs if isinstance(o, dict) and isinstance(o.get("id"), str)} if isinstance(objs, list) else {}


def _action(obj: dict[str, Any], action_id: str) -> dict[str, Any] | None:
    actions = obj.get("actions")
    for act in actions if isinstance(actions, list) else []:
        if isinstance(act, dict) and act.get("id") == action_id:
            return act
    return None


def _uses_limit(act: dict[str, Any]) -> int | None:
    reuse = act.get("reuse", "unlimited")
    if reuse == "once":
        return 1
    if _is_int(reuse) and reuse >= 1:
        return int(reuse)
    return None


COST_KEYS = ("action", "movement_ft")
MAX_DICE = 100  # a definition may roll at most this many dice
MAX_SIDES = 1000


def _cost(act: dict[str, Any]) -> dict[str, int]:
    """The action's cost with every key present. Call only after `_definition_ok`."""
    raw = act.get("cost", {"action": 1})
    return {k: int(raw.get(k, 0)) for k in COST_KEYS}


def _dice_ok(expr: Any) -> bool:
    if not isinstance(expr, str) or not expr.strip() or len(expr) > 64:
        return False
    try:
        terms, _flat = parse_dice_expr(expr)
    except ValueError:
        return False
    return bool(terms) and sum(c for _s, c, _d in terms) <= MAX_DICE and all(
        1 <= d <= MAX_SIDES for _s, _c, d in terms
    )


def _states_ok(obj: dict[str, Any]) -> list[str] | None:
    states = obj.get("states")
    if not isinstance(states, list) or not states:
        return None
    ids: list[str] = []
    for st in states:
        if not isinstance(st, dict) or not isinstance(st.get("id"), str):
            return None
        for flag in ("blocks_move", "blocks_sight"):
            if not isinstance(st.get(flag, False), bool):
                return None
        ids.append(st["id"])
    return ids


def _ost_ok(ost: Any) -> bool:
    return (
        isinstance(ost, dict)
        and isinstance(ost.get("state"), str)
        and (ost.get("hp") is None or _is_int(ost.get("hp")))
        and isinstance(ost.get("uses", {}), dict)
        and all(_is_int(v) and v >= 0 for v in (ost.get("uses") or {}).values())
    )


def _str_list(v: Any) -> bool:
    return v is None or (isinstance(v, list) and all(isinstance(x, str) for x in v))


def _definition_ok(objs: dict[str, dict[str, Any]], obj: dict[str, Any], act: dict[str, Any], state: dict[str, Any]) -> bool:
    """Fail closed: every definition field this action will read is well formed.

    Checked before any RNG draw, so a malformed module or state is a `bad_action`
    rejection with no draws and no state change, never an exception.
    """
    state_ids = _states_ok(obj)
    if state_ids is None:
        return False
    frm = act.get("from_states")
    if not isinstance(frm, list) or not frm or not all(isinstance(x, str) for x in frm):
        return False
    if act.get("tool") is not None and not isinstance(act.get("tool"), str):
        return False
    reuse = act.get("reuse", "unlimited")
    if not (reuse in ("unlimited", "once") if isinstance(reuse, str) else (_is_int(reuse) and reuse >= 1)):
        return False
    cost = act.get("cost", {"action": 1})
    if not isinstance(cost, dict) or any(k not in COST_KEYS or not _is_int(v) or v < 0 for k, v in cost.items()):
        return False
    mode = act.get("resolve", "auto")
    if mode == "check":
        chk = act.get("check")
        if not isinstance(chk, dict) or not _is_int(chk.get("dc")):
            return False
        skill, ability = chk.get("skill"), chk.get("ability")
        if not isinstance(skill, str) or (skill not in _SKILL_ABILITY and skill not in _ABILITIES):
            return False
        if ability is not None and ability not in _ABILITIES:
            return False
    elif mode == "damage":
        dmg = act.get("damage")
        if not isinstance(dmg, dict) or not _dice_ok(dmg.get("dice")):
            return False
        if dmg.get("ability") is not None and dmg.get("ability") not in _ABILITIES:
            return False
        if not _is_int(obj.get("hp")) or obj["hp"] < 1:
            return False
        thr = obj.get("damage_threshold", 0)
        if not _is_int(thr) or thr < 0:
            return False
        if act.get("on_break") not in state_ids:
            return False
    elif mode != "auto":
        return False
    for key in ("on_success", "on_failure"):
        br = act.get(key)
        if br is None:
            continue
        if not isinstance(br, dict):
            return False
        if br.get("set_state") is not None and br.get("set_state") not in state_ids:
            return False
        if not _str_list(br.get("reveal_secrets")) or not _str_list(br.get("give_items")):
            return False
        if not isinstance(br.get("noise", False), bool):
            return False
        links = br.get("links")
        if links is None:
            continue
        if not isinstance(links, list):
            return False
        for link in links:
            if not isinstance(link, dict) or not isinstance(link.get("object_id"), str):
                return False
            tgt = objs.get(link["object_id"])
            tgt_ids = _states_ok(tgt) if isinstance(tgt, dict) else None
            if tgt_ids is None or link.get("set_state") not in tgt_ids or not _str_list(link.get("from_states")):
                return False
            if link["object_id"] in state["objects"] and not _ost_ok(state["objects"][link["object_id"]]):
                return False
    return True


def _obj_state_ok(state: dict[str, Any]) -> bool:
    items = state.get("items")
    return (
        isinstance(state.get("objects"), dict)
        and isinstance(state.get("secrets_revealed"), list)
        and isinstance(items, dict)
        and all(isinstance(v, list) and all(isinstance(x, str) for x in v) for v in items.values())
    )


def _hidden(obj: dict[str, Any], ost: dict[str, Any] | None) -> bool:
    return bool(obj.get("hidden")) and not bool((ost or {}).get("revealed"))


def _echo(v: Any) -> str:
    return v[:ID_ECHO_MAX] if isinstance(v, str) else ""


def is_rejection(x: Any) -> bool:
    """True for an `ObjectRejection` (it has a reason and no success flag)."""
    return isinstance(x, dict) and "reason" in x and "success" not in x


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


def initial_object_state(module: dict[str, Any]) -> dict[str, Any]:
    """Fresh object state for a loaded module. Objects hold their `contents`."""
    objects: dict[str, Any] = {}
    items: dict[str, list[str]] = {}
    for oid, obj in _objects_by_id(module).items():
        uses = {act["id"]: 0 for act in obj.get("actions") or [] if isinstance(act, dict) and _uses_limit(act) is not None}
        objects[oid] = {
            "state": str(obj.get("start_state")),
            "hp": int(obj["hp"]) if _is_int(obj.get("hp")) else None,
            "uses": uses,
        }
        if obj.get("contents"):
            items[oid] = [str(i) for i in obj["contents"]]
    return {"objects": objects, "secrets_revealed": [], "items": items}


def give_starting_items(state: dict[str, Any], actor_id: str, item_ids: list[str] | None) -> dict[str, Any]:
    """New state with `item_ids` (a prefab's `items`) added to `actor_id`, without duplicates."""
    out = copy.deepcopy(state)
    held = out.setdefault("items", {}).setdefault(str(actor_id), [])
    for iid in item_ids or []:
        if isinstance(iid, str) and iid not in held:
            held.append(iid)
    return out


def blocking_states(module: dict[str, Any], obj_state: dict[str, Any]) -> dict[str, str]:
    """`{oid: current state}` for every object, the input `module.engine_terrain` wants."""
    cur = (obj_state or {}).get("objects") or {}
    out: dict[str, str] = {}
    for oid, obj in _objects_by_id(module).items():
        st = (cur.get(oid) or {}).get("state")
        out[oid] = str(st) if isinstance(st, str) else str(obj.get("start_state"))
    return out


def actor_from_combatant(src: dict[str, Any], actor_id: str | None = None) -> dict[str, Any]:
    """Build the `actor` dict `resolve_object` wants from a `compile_character` result,
    its `statblock`, or an engine combatant.

    Skill slugs are normalised to the module's underscore form. Combatants carry no
    skill list, so a bare combatant is proficient in no skills. Tool proficiency: the
    engine records none, so rogues are treated as proficient with Thieves' Tools.
    """
    sb = src.get("statblock") if isinstance(src, dict) and isinstance(src.get("statblock"), dict) else src
    sb = sb if isinstance(sb, dict) else {}
    abilities_raw = sb.get("abilities") if isinstance(sb.get("abilities"), dict) else {}
    abilities = {ab: int(abilities_raw[ab]) if _is_int(abilities_raw.get(ab)) else 10 for ab in _ABILITIES}
    skills_raw = sb.get("skill_proficiencies")
    if not isinstance(skills_raw, list):
        skills_raw = sb.get("skills") if isinstance(sb.get("skills"), list) else []
    skills = sorted({_slug(s) for s in skills_raw if isinstance(s, str)})
    cls = _slug(sb.get("class") or sb.get("source_id") or "")
    tools = [THIEVES_TOOLS] if cls == "rogue" else []
    pb = sb.get("proficiency_bonus")
    return {
        "id": str(actor_id if actor_id is not None else (sb.get("id") or src.get("id") or "")),
        "abilities": abilities,
        "proficiency_bonus": int(pb) if _is_int(pb) else 2,
        "skills": skills,
        "tool_proficiencies": tools,
    }


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def _available_actions(obj: dict[str, Any], ost: dict[str, Any]) -> list[str]:
    state = ost.get("state")
    out: list[str] = []
    for act in obj.get("actions") or []:
        if not isinstance(act, dict) or state not in (act.get("from_states") or []):
            continue
        limit = _uses_limit(act)
        if limit is not None and int((ost.get("uses") or {}).get(act["id"], 0)) >= limit:
            continue
        out.append(str(act["id"]))
    return out


def object_views_for(module: dict[str, Any], obj_state: dict[str, Any], object_ids: Any) -> list[ObjectView]:
    """Player-safe views for `object_ids`, in the order given. Unknown and hidden ids are
    skipped silently. Views carry no story, contents, links, DCs or tools."""
    objs = _objects_by_id(module)
    cur = (obj_state or {}).get("objects") or {}
    out: list[ObjectView] = []
    seen: set[str] = set()
    for oid in object_ids or []:
        if not isinstance(oid, str) or oid in seen or oid not in objs:
            continue
        obj = objs[oid]
        ost = cur.get(oid) or {"state": obj.get("start_state"), "uses": {}}
        if _hidden(obj, ost):
            continue
        seen.add(oid)
        out.append(
            {
                "id": oid,
                "kind": obj.get("kind"),
                "pos": _pos_dict(obj.get("pos")) or {"x": 0, "y": 0},
                "state": str(ost.get("state")),
                "name": str(obj.get("name") or oid),
                "actions": _available_actions(obj, ost),
            }
        )
    return out


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def _reject(event_id: int, actor_id: Any, object_id: Any, action: Any, reason: str) -> ObjectRejection:
    return {
        "event_id": int(event_id) if _is_int(event_id) else 0,
        "actor_id": _echo(actor_id),
        "object_id": _echo(object_id),
        "action": _echo(action),
        "reason": reason,  # type: ignore[typeddict-item]
        "detail": _DETAIL[reason],
    }


def _check_roll(act: dict[str, Any], actor: dict[str, Any], rng: DeterministicRNG) -> dict[str, Any]:
    chk = act.get("check") or {}
    skill = chk.get("skill")
    ability = chk.get("ability")
    if ability not in _ABILITIES:
        ability = skill if skill in _ABILITIES else _SKILL_ABILITY.get(str(skill), "str")
    abilities = actor.get("abilities") if isinstance(actor.get("abilities"), dict) else {}
    modifier = _mod(abilities.get(ability, 10))
    raw_skills = actor.get("skills") if isinstance(actor.get("skills"), list) else []
    raw_tools = actor.get("tool_proficiencies") if isinstance(actor.get("tool_proficiencies"), list) else []
    skills = {_slug(s) for s in raw_skills if isinstance(s, str)}
    tools = {_slug(t) for t in raw_tools if isinstance(t, str)}
    tool = act.get("tool")
    proficient = (isinstance(skill, str) and skill not in _ABILITIES and _slug(skill) in skills) or (
        isinstance(tool, str) and _slug(tool) in tools
    )
    if proficient:
        pb = actor.get("proficiency_bonus")
        modifier += int(pb) if _is_int(pb) else 2
    d20 = rng.roll_d20("normal")
    total = int(d20["chosen"]) + modifier
    dc = int(chk.get("dc", 10))
    return {
        "kind": "check",
        "skill": str(skill) if skill is not None else ability,
        "dc": dc,
        "rolls": list(d20["rolls"]),
        "modifier": modifier,
        "total": total,
        "success": total >= dc,
    }


def _damage_roll(act: dict[str, Any], actor: dict[str, Any], rng: DeterministicRNG) -> dict[str, Any]:
    dmg = act.get("damage") if isinstance(act.get("damage"), dict) else {}
    ability = dmg.get("ability") if dmg.get("ability") in _ABILITIES else "str"
    abilities = actor.get("abilities") if isinstance(actor.get("abilities"), dict) else {}
    modifier = _mod(abilities.get(ability, 10))
    rolled = roll_dice_expr(str(dmg["dice"]), rng)  # validated by _definition_ok; never substituted
    modifier += int(rolled["modifier"])
    total = max(1, sum(int(r) for r in rolled["rolls"]) + modifier)
    return {"kind": "damage", "skill": ability, "rolls": list(rolled["rolls"]), "modifier": modifier, "total": total}


def resolve_object(
    module: dict[str, Any],
    obj_state: dict[str, Any],
    intent: ObjectIntent | Any,
    *,
    actor: dict[str, Any],
    actor_pos: dict[str, Any],
    can_see: Callable[[dict[str, Any]], bool],
    budget: dict[str, Any],
    rng: DeterministicRNG,
    event_id: int,
    in_combat: bool = False,
    known: Callable[[str], bool] | None = None,
) -> tuple[ObjectResult | ObjectRejection, dict[str, Any]]:
    """Validate and resolve one object intent. Returns `(result_or_rejection, new_state)`.

    Pure: inputs are never mutated (only `rng` advances, and only on success of
    validation). A rejection returns a deep copy of `obj_state`, unchanged.

    `known(oid)` says whether the actor's party has already seen the object. An object
    out of sight that the party doesn't know is answered as `unknown_object`, exactly
    like a missing id, so a player can't probe for objects; `not_visible` is only for
    known objects. With `known=None`, every out-of-sight object is `unknown_object`.
    """
    state = copy.deepcopy(obj_state if isinstance(obj_state, dict) else {})
    for key, empty in (("objects", {}), ("secrets_revealed", []), ("items", {})):
        if key not in state:
            state[key] = empty
    it = intent if isinstance(intent, dict) else {}
    actor = actor if isinstance(actor, dict) else {}
    actor_id = str(actor.get("id") or "")
    req_actor, req_obj, req_action = it.get("actor_id"), it.get("object_id"), it.get("action")

    def reject(reason: str) -> tuple[ObjectRejection, dict[str, Any]]:
        return _reject(event_id, req_actor if isinstance(req_actor, str) else actor_id, req_obj, req_action, reason), state

    # A malformed object state fails closed before anything else reads it.
    if not _obj_state_ok(state):
        return reject("bad_action")
    # 0. The intent must be for the acting actor.
    if req_actor is not None and req_actor != actor_id:
        return reject("not_your_turn")
    # 1. Unknown or hidden (same answer, never confirm a hidden object).
    objs = _objects_by_id(module)
    obj = objs.get(req_obj) if isinstance(req_obj, str) else None
    if obj is None or obj.get("kind") not in V1_RESOLVED_KINDS:
        return reject("unknown_object")
    ost = state["objects"].get(req_obj)
    if ost is None:
        ost = {"state": str(obj.get("start_state")), "hp": obj.get("hp") if _is_int(obj.get("hp")) else None, "uses": {}}
    if not isinstance(ost, dict):
        ost = {}
    if _hidden(obj, ost):
        return reject("unknown_object")
    pos = _pos_dict(obj.get("pos"))
    if pos is None:
        return reject("unknown_object")
    # 2. Visible.
    if not can_see(dict(pos)):
        return reject("not_visible" if known is not None and known(req_obj) is True else "unknown_object")
    # 3. Within reach (Chebyshev, the engine's distance_ft).
    apos = _pos_dict(actor_pos)
    if apos is None or max(abs(apos["x"] - pos["x"]), abs(apos["y"] - pos["y"])) > REACH_FT:
        return reject("out_of_reach")
    # 4. The action exists.
    act = _action(obj, req_action) if isinstance(req_action, str) else None
    if act is None:
        return reject("bad_action")
    # 4b. Fail closed on any malformed definition or object state the action reads.
    if not _ost_ok(ost) or not _definition_ok(objs, obj, act, state):
        return reject("bad_action")
    # 5. Allowed from the current state.
    cur = str(ost.get("state"))
    if cur not in (act.get("from_states") or []):
        if cur in ("barred", "locked"):
            return reject(cur)
        return reject("wrong_state")
    # 6. Tool.
    tool = act.get("tool")
    if isinstance(tool, str) and tool not in (state["items"].get(actor_id) or []):
        return reject("missing_tool")
    # 7. Uses.
    limit = _uses_limit(act)
    used = int((ost.get("uses") or {}).get(act["id"], 0) or 0)
    if limit is not None and used >= limit:
        return reject("no_uses_left")
    # 8. Action economy.
    costs = _cost(act)
    budget = budget if isinstance(budget, dict) else {}
    for key, need in costs.items():
        have = budget.get(key)
        if need > 0 and (not _is_int(have) or have < need):
            return reject("insufficient_actions")
    # 9. Exploration only in v1.
    if in_combat:
        return reject("in_combat")

    # ---- Resolve. RNG draws happen only below, in a fixed order. ----
    state["objects"][req_obj] = ost
    before_flags: dict[str, dict[str, bool]] = {req_obj: object_state_flags(obj, cur)}
    rolls: list[dict[str, Any]] = []
    damage = 0
    mode = act.get("resolve", "auto")
    new_state = cur
    if mode == "check":
        roll = _check_roll(act, actor, rng)
        rolls.append(roll)
        success = bool(roll["success"])
    elif mode == "damage":
        roll = _damage_roll(act, actor, rng)
        threshold = int(obj.get("damage_threshold", 0) or 0)
        dealt = roll["total"] if roll["total"] >= threshold else 0
        roll["success"] = dealt > 0
        rolls.append(roll)
        success = dealt > 0
        damage = dealt
        hp_now = ost.get("hp") if _is_int(ost.get("hp")) else int(obj.get("hp", 1))
        hp_now = max(0, hp_now - dealt)
        ost["hp"] = hp_now
        if hp_now <= 0 and isinstance(act.get("on_break"), str):
            new_state = act["on_break"]
    else:
        success = True

    if limit is not None:
        ost.setdefault("uses", {})[act["id"]] = used + 1

    branch = act.get("on_success" if success else "on_failure")
    branch = branch if isinstance(branch, dict) else {}
    if new_state == cur and isinstance(branch.get("set_state"), str):
        new_state = branch["set_state"]
    ost["state"] = new_state

    linked: list[dict[str, str]] = []
    after_flags: dict[str, dict[str, bool]] = {}
    if success:
        for link in branch.get("links") or []:
            if not isinstance(link, dict):
                continue
            tid = link.get("object_id")
            tgt = objs.get(tid) if isinstance(tid, str) else None
            if tgt is None or tid == req_obj:
                continue
            tst = state["objects"].setdefault(
                tid, {"state": str(tgt.get("start_state")), "hp": tgt.get("hp") if _is_int(tgt.get("hp")) else None, "uses": {}}
            )
            t_before = str(tst.get("state"))
            frm = link.get("from_states") or []
            to = link.get("set_state")
            if not isinstance(to, str) or (frm and t_before not in frm):
                continue
            before_flags.setdefault(tid, object_state_flags(tgt, t_before))
            tst["state"] = to
            after_flags[tid] = object_state_flags(tgt, to)
            if not _hidden(tgt, tst):
                linked.append({"object_id": tid, "state_before": t_before, "state_after": to})
    after_flags[req_obj] = object_state_flags(obj, new_state)

    revealed: list[str] = []
    for sid in branch.get("reveal_secrets") or []:
        if isinstance(sid, str) and sid not in state["secrets_revealed"] and sid not in revealed:
            revealed.append(sid)
    state["secrets_revealed"].extend(revealed)

    transfers: list[dict[str, str]] = []
    holding = state["items"].get(req_obj) or []
    for iid in branch.get("give_items") or []:
        if isinstance(iid, str) and iid in holding:
            holding.remove(iid)
            state["items"].setdefault(actor_id, []).append(iid)
            transfers.append({"item_id": iid, "from_id": req_obj, "to_id": actor_id})
    if req_obj in state["items"]:
        state["items"][req_obj] = holding

    sight = any(before_flags[k]["blocks_sight"] != after_flags[k]["blocks_sight"] for k in after_flags)
    move = any(before_flags[k]["blocks_move"] != after_flags[k]["blocks_move"] for k in after_flags)

    result: ObjectResult = {
        "event_id": int(event_id) if _is_int(event_id) else 0,
        "actor_id": actor_id,
        "object_id": req_obj,
        "action": act["id"],
        "success": success,
        "state_before": cur,
        "state_after": new_state,
        "rolls": rolls,  # type: ignore[typeddict-item]
        "costs": costs,
        "damage": damage,
        "object_hp": ost.get("hp") if _is_int(ost.get("hp")) else None,
        "linked_effects": linked,  # type: ignore[typeddict-item]
        "secrets_revealed": revealed,
        "items_transferred": transfers,  # type: ignore[typeddict-item]
        "noise": bool(branch.get("noise", False)),
        "sight_changed": sight,
        "move_changed": move,
    }
    return result, state


__all__ = [
    "REACH_FT",
    "REJECTION_ORDER",
    "THIEVES_TOOLS",
    "initial_object_state",
    "give_starting_items",
    "blocking_states",
    "actor_from_combatant",
    "object_views_for",
    "resolve_object",
    "is_rejection",
]
