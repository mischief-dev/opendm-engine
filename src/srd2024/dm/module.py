"""Module format v1 for AI DM one-shots: schema, validator and loader (#222, I1).

A module is one JSON document. The engine reads the map, rooms, exits, objects, cast,
encounters, prefabs and start. The DM layer reads the story fields: `hook`, room and
object `story` text, `secrets`, `arc`, `choices` and `resolutions`. Story fields are
DM-scope data: no player payload may carry them until the engine has revealed them.

Coordinates are engine feet on a 5-ft grid, the same as `engine/combat.py` terrain:
`{"x": 15, "y": 10}` and `[x, y]` pairs. A room's area is a list of inclusive
rectangles `[x1, y1, x2, y2]`.

`validate_module(raw)` returns a list of problems (empty when valid). `load_module`
raises `ModuleError` with all of them. The validator checks shape, references between
objects, items, secrets, rooms, cast, encounters, choices and resolutions, that every
object state named by an action or link exists, that each action's target state is
reachable from the start state, and that positions sit inside the bounds and off walls.

The arc, choice and resolution fields are PROVISIONAL until the DM swarm's fields land
through CTO (by 4 PM ET, Nov 29). After I1, changes go through CTO only.
"""

from __future__ import annotations

import copy
import json
import re
import unicodedata
from pathlib import Path
from typing import Any

MODULE_SCHEMA = "srd2024.dm.module/1"
_DICE_RE = re.compile(r"^(?:[1-9]|1[0-9]|20)d(?:4|6|8|10|12|20)$")
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
FIXTURE_MODULE = FIXTURE_DIR / "lamplighters-vault.module.json"

OBJECT_KINDS = ("door", "lever", "container", "trap", "mechanism", "special")
V1_RESOLVED_KINDS = ("door", "lever", "container")  # trap/mechanism/special: deferred
RESOLVE_MODES = ("auto", "check", "damage")
CHECK_ABILITIES = ("str", "dex", "con", "int", "wis", "cha")
CHECK_SKILLS = (
    "athletics",
    "acrobatics",
    "sleight_of_hand",
    "stealth",
    "arcana",
    "history",
    "investigation",
    "nature",
    "religion",
    "animal_handling",
    "insight",
    "medicine",
    "perception",
    "survival",
    "deception",
    "intimidation",
    "performance",
    "persuasion",
)
REUSE = ("unlimited", "once")  # or a positive int (N uses)
CAST_SIDES = ("enemy", "neutral", "ally")
TRIGGERS = ("enter_room", "object", "talk", "manual")
OUTCOMES = ("victory", "defeat", "retreat", "choice", "other")
SECRET_FALLBACKS = ("enter_room", "choice")  # reveal to the party on entering the room, or when the choice opens
MAX_PARTY_LIMIT = 6
ID_MAX = 64
TEXT_MAX = 4000
PUBLIC_TEXT_MAX = 600
PUBLIC_TEXT_WINDOW = 20  # public text may share no run this long with DM text, unless it is all inside one public name or choice text


class ModuleError(ValueError):
    """The module failed validation. `problems` lists every problem found."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("invalid module: " + "; ".join(self.problems[:10]) + (" ..." if len(self.problems) > 10 else ""))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _Table(dict):
    """An id table whose lookups treat an unhashable key (a fuzzed list or dict) as absent."""

    def __contains__(self, key: object) -> bool:
        try:
            return dict.__contains__(self, key)
        except TypeError:
            return False

    def get(self, key: Any, default: Any = None) -> Any:
        try:
            return dict.get(self, key, default)
        except TypeError:
            return default


class _Set(set):
    def __contains__(self, key: object) -> bool:
        try:
            return set.__contains__(self, key)
        except TypeError:
            return False


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_id(v: Any) -> bool:
    return (
        isinstance(v, str)
        and 0 < len(v) <= ID_MAX
        and all(c.isalnum() or c in "-_" for c in v)
        and v[0].isalnum()
    )


def _pos(raw: Any) -> tuple[int, int] | None:
    if isinstance(raw, dict) and _is_int(raw.get("x")) and _is_int(raw.get("y")):
        x, y = raw["x"], raw["y"]
    elif isinstance(raw, list) and len(raw) == 2 and all(_is_int(v) for v in raw):
        x, y = raw
    else:
        return None
    if x % 5 or y % 5:
        return None
    return int(x), int(y)


def room_cells(room: dict[str, Any]) -> set[tuple[int, int]]:
    """Every 5-ft cell (feet coordinates) inside a room's rectangles."""
    cells: set[tuple[int, int]] = set()
    for rect in room.get("area") or []:
        x1, y1, x2, y2 = (int(v) for v in rect)
        for x in range(min(x1, x2), max(x1, x2) + 1, 5):
            for y in range(min(y1, y2), max(y1, y2) + 1, 5):
                cells.add((x, y))
    return cells


def wall_cells(module: dict[str, Any]) -> set[tuple[int, int]]:
    return {(int(w[0]), int(w[1])) for w in (module.get("map") or {}).get("walls") or []}


def room_of(module: dict[str, Any], pos: Any) -> str | None:
    """Id of the room holding `pos`, or None for corridors, doorways and walls."""
    p = _pos(pos)
    if p is None:
        return None
    for room in module.get("rooms") or []:
        if p in room_cells(room):
            return str(room["id"])
    return None


def object_state_flags(obj: dict[str, Any], state: str) -> dict[str, bool]:
    """`{"blocks_move": ..., "blocks_sight": ...}` for an object in `state`."""
    for st in obj.get("states") or []:
        if st.get("id") == state:
            return {"blocks_move": bool(st.get("blocks_move")), "blocks_sight": bool(st.get("blocks_sight"))}
    return {"blocks_move": False, "blocks_sight": False}


def engine_terrain(module: dict[str, Any], object_states: dict[str, str] | None = None) -> dict[str, Any]:
    """Engine `terrain` dict for the current object states: map walls plus every object
    whose state blocks movement or sight (closed doors) as a wall cell.

    v1 treats "blocks sight" and "blocks movement" together, because engine line of sight
    and pathing both read `walls`. Objects that block only one of them are a v2 item.
    """
    m = module.get("map") or {}
    walls = {(int(w[0]), int(w[1])) for w in m.get("walls") or []}
    states = object_states or {}
    for obj in module.get("objects") or []:
        st = states.get(obj["id"], obj.get("start_state"))
        flags = object_state_flags(obj, st)
        if flags["blocks_move"] or flags["blocks_sight"]:
            p = _pos(obj.get("pos"))
            if p is not None:
                walls.add(p)
    out: dict[str, Any] = {"walls": [[x, y] for x, y in sorted(walls)]}
    if m.get("difficult_terrain"):
        out["difficult_terrain"] = copy.deepcopy(m["difficult_terrain"])
    if m.get("cover"):
        out["cover"] = copy.deepcopy(m["cover"])
    return out


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _recs(raw: Any, key: str) -> list[dict[str, Any]]:
    v = raw.get(key) if isinstance(raw, dict) else None
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def public_text(module: Any) -> dict[str, Any]:
    """The only module prose a narrator may say as written: `{"intro": str, "rooms": {room id: str}}`.
    Declaring a text makes it player-visible. Nothing else from the module is included."""
    intro = module.get("public_intro") if isinstance(module, dict) else None
    rooms = {r["id"]: r["public_description"] for r in _recs(module, "rooms") if isinstance(r.get("id"), str) and isinstance(r.get("public_description"), str)}
    return {"intro": intro if isinstance(intro, str) else "", "rooms": rooms}


def engine_module(module: dict[str, Any]) -> dict[str, Any]:
    """A deep copy of `module` without exactly `public_intro` and `rooms[].public_description`,
    which are display only (#251). The engine hashes and stores this copy, so the text can't
    change play, a digest or a replay. Everything else, DM text included, is kept."""
    out = copy.deepcopy(module)
    out.pop("public_intro", None)
    for room in _recs(out, "rooms"):
        room.pop("public_description", None)
    return out


def dm_texts(raw: Any) -> list[str]:
    """Every DM-only prose string in a module, as written. Never raises."""
    out: list[Any] = [raw.get("hook"), raw.get("description")] if isinstance(raw, dict) else []
    out += [x.get("text") for key in ("secrets", "resolutions") for x in _recs(raw, key)]
    out += [x.get("story") for key in ("rooms", "cast", "items") for x in _recs(raw, key)]
    for o in _recs(raw, "objects"):
        if isinstance(o.get("story"), dict):
            out += list(o["story"].values())
    return [t for t in out if isinstance(t, str) and t.strip()]


def _public_text_problem(raw: dict[str, Any], text: Any) -> str | None:
    """Why `text` can't be public, or None. At least as strict as the narration leak gate: whole
    DM strings of any length, and any shared 20-character run, ignoring case and spacing."""
    if not isinstance(text, str) or not text or len(text) > PUBLIC_TEXT_MAX:
        return f"must be a non-empty string of at most {PUBLIC_TEXT_MAX} characters"
    if " ".join(text.split()) != text or any(ch in "<>" or unicodedata.category(ch)[0] == "C" for ch in text):
        return "must be one line of plain text (no control characters, angle brackets or extra spaces)"
    low = text.lower()
    names = {x["name"].lower() for key in ("rooms", "objects", "cast") for x in _recs(raw, key) if isinstance(x.get("name"), str) and x["name"].strip()}
    dm = [" ".join(t.lower().split()) for t in dm_texts(raw)]
    if any(w and w in low for t in dm for w in (t, t.rstrip(" .!?")) if w not in names):
        return "contains DM text"
    public = set(names)
    for ch in _recs(raw, "choices"):
        public |= {" ".join(t.lower().split()) for t in (ch.get("prompt"), *(o.get("label") for o in _recs(ch, "options"))) if isinstance(t, str) and t.strip()}
    n = PUBLIC_TEXT_WINDOW
    runs = {low[i : i + n] for i in range(len(low) - n + 1)}
    # Only a run wholly inside one public string (edge spaces and punctuation aside) is allowed. Names aren't masked: that would
    # split "Wren lit the false l" into pieces too short to match.
    runs = {r for r in runs if not any(r.strip(" .,;:!?") in name for name in public)}
    if any(t[i : i + n] in runs for t in dm for i in range(len(t) - n + 1)):
        return f"shares a run of {n} or more characters with DM text"
    return None


def validate_module(raw: Any) -> list[str]:
    """Every problem with `raw` as a module v1 document (empty when valid). Never raises."""
    if not isinstance(raw, dict):
        return ["module must be a JSON object"]
    p: list[str] = []
    try:
        _validate(raw, p)
    except (TypeError, AttributeError, KeyError, ValueError, IndexError) as exc:
        # A field of the wrong JSON type deep inside the document. Report it, never crash.
        p.append(f"malformed module ({type(exc).__name__}): a field has the wrong type")
    return p


def _validate(raw: dict[str, Any], p: list[str]) -> None:  # noqa: C901 - a flat list of checks reads best
    if raw.get("schema") != MODULE_SCHEMA:
        p.append(f"schema must be {MODULE_SCHEMA!r}")
    for key in ("id", "title", "license"):
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            p.append(f"{key} must be a non-empty string")
    if "id" in raw and not _is_id(raw.get("id")):
        p.append("id must be a short slug (letters, digits, - and _)")

    settings = raw.get("settings") or {}
    if not isinstance(settings, dict):
        p.append("settings must be an object")
        settings = {}
    if "shared_memory" in settings and not isinstance(settings["shared_memory"], bool):
        p.append("settings.shared_memory must be true or false")
    for k in ("sight_range_ft", "max_party", "min_party"):
        if k in settings and (not _is_int(settings[k]) or settings[k] < 1):
            p.append(f"settings.{k} must be a positive integer")
    if _is_int(settings.get("max_party")) and settings["max_party"] > MAX_PARTY_LIMIT:
        p.append(f"settings.max_party must be at most {MAX_PARTY_LIMIT}")

    # Map --------------------------------------------------------------------
    m = raw.get("map")
    bounds = None
    walls: set[tuple[int, int]] = set()
    if not isinstance(m, dict):
        p.append("map must be an object with bounds and walls")
    else:
        b = m.get("bounds")
        if not isinstance(b, dict) or not all(_is_int(b.get(k)) for k in ("min_x", "min_y", "max_x", "max_y")):
            p.append("map.bounds needs integer min_x, min_y, max_x, max_y")
        elif any(b[k] % 5 for k in b) or b["min_x"] > b["max_x"] or b["min_y"] > b["max_y"]:
            p.append("map.bounds must be 5-ft aligned with min <= max")
        else:
            bounds = b
            if (b["max_x"] - b["min_x"]) // 5 + 1 > 60 or (b["max_y"] - b["min_y"]) // 5 + 1 > 60:
                p.append("map is larger than 60x60 tiles")
        for i, w in enumerate(m.get("walls") or []):
            wp = _pos(w)
            if wp is None:
                p.append(f"map.walls[{i}] must be a 5-ft aligned [x, y]")
            else:
                walls.add(wp)
        for key in ("difficult_terrain", "cover"):
            if key in m and not isinstance(m[key], list):
                p.append(f"map.{key} must be a list")

    def in_bounds(pt: tuple[int, int]) -> bool:
        return bounds is None or (bounds["min_x"] <= pt[0] <= bounds["max_x"] and bounds["min_y"] <= pt[1] <= bounds["max_y"])

    def check_pos(raw_pos: Any, where: str, *, allow_wall: bool = False) -> tuple[int, int] | None:
        pt = _pos(raw_pos)
        if pt is None:
            p.append(f"{where} must be a 5-ft aligned position")
            return None
        if not in_bounds(pt):
            p.append(f"{where} {pt} is outside map.bounds")
        if not allow_wall and pt in walls:
            p.append(f"{where} {pt} is on a wall")
        return pt

    def ids_of(key: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = _Table()
        items = raw.get(key)
        if items is None:
            items = []
        if not isinstance(items, list):
            p.append(f"{key} must be a list")
            return out
        for i, it in enumerate(items):
            if not isinstance(it, dict) or not _is_id(it.get("id")):
                p.append(f"{key}[{i}] needs a slug id")
                continue
            if it["id"] in out:
                p.append(f"{key}: duplicate id {it['id']!r}")
            out[it["id"]] = it
        return out

    rooms = ids_of("rooms")
    objects = ids_of("objects")
    items = ids_of("items")
    secrets = ids_of("secrets")
    cast = ids_of("cast")
    encounters = ids_of("encounters")
    choices = ids_of("choices")
    resolutions = ids_of("resolutions")
    prefabs = ids_of("prefabs")
    if not rooms:
        p.append("rooms must list at least one room")
    if not prefabs:
        p.append("prefabs must list at least one prefab character")

    def text_ok(v: Any, where: str, *, required: bool = False) -> None:
        if v is None and not required:
            return
        if not isinstance(v, str) or (required and not v.strip()) or len(v) > TEXT_MAX:
            p.append(f"{where} must be a string of at most {TEXT_MAX} characters")

    # Rooms and exits ----------------------------------------------------------
    exits: dict[str, dict[str, Any]] = _Table()
    cell_owner: dict[tuple[int, int], str] = {}
    for rid, room in rooms.items():
        text_ok(room.get("name"), f"rooms.{rid}.name", required=True)
        text_ok(room.get("story"), f"rooms.{rid}.story")
        if room.get("public_description") is not None and (why := _public_text_problem(raw, room["public_description"])):
            p.append(f"rooms.{rid}.public_description {why}")
        area = room.get("area")
        if not isinstance(area, list) or not area:
            p.append(f"rooms.{rid}.area must be a non-empty list of [x1, y1, x2, y2]")
            continue
        ok = True
        for i, rect in enumerate(area):
            if not (isinstance(rect, list) and len(rect) == 4 and all(_is_int(v) and v % 5 == 0 for v in rect)):
                p.append(f"rooms.{rid}.area[{i}] must be 5-ft aligned [x1, y1, x2, y2]")
                ok = False
        if not ok:
            continue
        if bounds is None:
            continue  # can't place a room without valid bounds; never rasterize unbounded rects
        for i, (x1, y1, x2, y2) in enumerate(area):
            if not (in_bounds((x1, y1)) and in_bounds((x2, y2))):
                p.append(f"rooms.{rid}.area[{i}] is outside map.bounds")
                ok = False
        if not ok:
            continue
        for c in room_cells(room):
            if not in_bounds(c):
                p.append(f"rooms.{rid} cell {c} is outside map.bounds")
                break
            if c in cell_owner:
                p.append(f"rooms.{rid} overlaps rooms.{cell_owner[c]} at {c}")
                break
            cell_owner[c] = rid
        for j, ex in enumerate(room.get("exits") or []):
            where = f"rooms.{rid}.exits[{j}]"
            if not isinstance(ex, dict) or not _is_id(ex.get("id")):
                p.append(f"{where} needs a slug id")
                continue
            if ex["id"] in exits:
                p.append(f"exit id {ex['id']!r} is duplicated")
            exits[ex["id"]] = {**ex, "_room": rid}
            text_ok(ex.get("label"), f"{where}.label", required=True)
            pt = check_pos(ex.get("pos"), f"{where}.pos")
            if pt is not None and pt not in room_cells(room):
                p.append(f"{where}.pos {pt} is not inside its room")
            if ex.get("to_room") is not None and ex.get("to_room") not in rooms:
                p.append(f"{where}.to_room {ex.get('to_room')!r} is not a room")
            if not isinstance(ex.get("leaves_module", False), bool):
                p.append(f"{where}.leaves_module must be true or false")

    # Items and secrets ---------------------------------------------------------
    for iid, it in items.items():
        text_ok(it.get("name"), f"items.{iid}.name", required=True)
        text_ok(it.get("story"), f"items.{iid}.story")
    for sid, s in secrets.items():
        text_ok(s.get("text"), f"secrets.{sid}.text", required=True)

    def check_refs(ids: Any, table: dict[str, Any], where: str) -> None:
        if ids is None:
            return
        if not isinstance(ids, list):
            p.append(f"{where} must be a list")
            return
        for x in ids:
            if x not in table:
                p.append(f"{where}: {x!r} does not exist")

    # Objects -----------------------------------------------------------------
    for oid, obj in objects.items():
        where = f"objects.{oid}"
        text_ok(obj.get("name"), f"{where}.name", required=True)
        kind = obj.get("kind")
        if kind not in OBJECT_KINDS:
            p.append(f"{where}.kind must be one of {OBJECT_KINDS}")
        elif kind not in V1_RESOLVED_KINDS:
            p.append(f"{where}.kind {kind!r} is reserved; v1 resolves {V1_RESOLVED_KINDS}")
        if obj.get("room") is not None and obj.get("room") not in rooms:
            p.append(f"{where}.room {obj.get('room')!r} is not a room")
        check_pos(obj.get("pos"), f"{where}.pos", allow_wall=False)
        if not isinstance(obj.get("hidden", False), bool):
            p.append(f"{where}.hidden must be true or false")
        states = obj.get("states")
        state_ids: list[str] = []
        if not isinstance(states, list) or not states:
            p.append(f"{where}.states must be a non-empty list")
        else:
            for k, st in enumerate(states):
                if not isinstance(st, dict) or not _is_id(st.get("id")):
                    p.append(f"{where}.states[{k}] needs a slug id")
                    continue
                state_ids.append(st["id"])
                for flag in ("blocks_move", "blocks_sight"):
                    if not isinstance(st.get(flag, False), bool):
                        p.append(f"{where}.states.{st['id']}.{flag} must be true or false")
        if len(set(state_ids)) != len(state_ids):
            p.append(f"{where}.states has duplicate ids")
        if obj.get("start_state") not in state_ids:
            p.append(f"{where}.start_state must be one of its states")
        if "hp" in obj and (not _is_int(obj["hp"]) or obj["hp"] < 1):
            p.append(f"{where}.hp must be a positive integer")
        if "ac" in obj and (not _is_int(obj["ac"]) or obj["ac"] < 1):
            p.append(f"{where}.ac must be a positive integer")
        if "damage_threshold" in obj and (not _is_int(obj["damage_threshold"]) or obj["damage_threshold"] < 0):
            p.append(f"{where}.damage_threshold must be a non-negative integer")
        check_refs(obj.get("contents"), items, f"{where}.contents")
        story = obj.get("story") or {}
        if not isinstance(story, dict):
            p.append(f"{where}.story must be an object of state id -> text")
        else:
            for st_id, txt in story.items():
                if st_id not in state_ids:
                    p.append(f"{where}.story names unknown state {st_id!r}")
                text_ok(txt, f"{where}.story.{st_id}")

        actions = obj.get("actions")
        if not isinstance(actions, list) or not actions:
            p.append(f"{where}.actions must be a non-empty list")
            continue
        edges: dict[str, set[str]] = {}
        action_ids: set[str] = set()
        for k, act in enumerate(actions):
            aw = f"{where}.actions[{k}]"
            if not isinstance(act, dict) or not _is_id(act.get("id")):
                p.append(f"{aw} needs a slug id")
                continue
            if act["id"] in action_ids:
                p.append(f"{aw}: duplicate action {act['id']!r} (one entry per action)")
            action_ids.add(act["id"])
            aw = f"{where}.actions.{act['id']}"
            frm = act.get("from_states")
            if not isinstance(frm, list) or not frm or any(s not in state_ids for s in frm):
                p.append(f"{aw}.from_states must list states of this object")
                frm = []
            mode = act.get("resolve", "auto")
            if mode not in RESOLVE_MODES:
                p.append(f"{aw}.resolve must be one of {RESOLVE_MODES}")
            if mode == "check":
                chk = act.get("check")
                if not isinstance(chk, dict) or not _is_int(chk.get("dc")) or not (1 <= chk["dc"] <= 30):
                    p.append(f"{aw}.check needs a dc from 1 to 30")
                elif chk.get("skill") not in CHECK_SKILLS + CHECK_ABILITIES:
                    p.append(f"{aw}.check.skill must be a skill or ability")
                elif chk.get("ability") is not None and chk.get("ability") not in CHECK_ABILITIES:
                    p.append(f"{aw}.check.ability must be one of {CHECK_ABILITIES}")
            if mode == "damage":
                if not _is_int(obj.get("hp")):
                    p.append(f"{aw}: resolve 'damage' needs objects.{oid}.hp")
                if act.get("on_break") not in state_ids:
                    p.append(f"{aw}.on_break must be a state of this object")
                dmg = act.get("damage")
                if not isinstance(dmg, dict) or not isinstance(dmg.get("dice"), str) or not _DICE_RE.match(dmg["dice"]):
                    p.append(f"{aw}.damage.dice must be dice like '1d8' (1-20 dice of d4..d20)")
                elif dmg.get("ability") is not None and dmg.get("ability") not in CHECK_ABILITIES:
                    p.append(f"{aw}.damage.ability must be one of {CHECK_ABILITIES}")
            if act.get("tool") is not None and act.get("tool") not in items:
                p.append(f"{aw}.tool {act.get('tool')!r} is not an item")
            reuse = act.get("reuse", "unlimited")
            if not (reuse in REUSE or (_is_int(reuse) and reuse >= 1)):
                p.append(f"{aw}.reuse must be 'unlimited', 'once' or a positive integer")
            cost = act.get("cost", {"action": 1})
            if not isinstance(cost, dict) or any(k not in ("action", "movement_ft") or not _is_int(v) or v < 0 for k, v in cost.items()):
                p.append(f"{aw}.cost may hold only non-negative integer action and movement_ft")
            for branch in ("on_success", "on_failure"):
                out = act.get(branch)
                if out is None:
                    continue
                bw = f"{aw}.{branch}"
                if not isinstance(out, dict):
                    p.append(f"{bw} must be an object")
                    continue
                to = out.get("set_state")
                if to is not None:
                    if to not in state_ids:
                        p.append(f"{bw}.set_state {to!r} is not a state of this object")
                    else:
                        for s in frm:
                            edges.setdefault(s, set()).add(to)
                check_refs(out.get("reveal_secrets"), secrets, f"{bw}.reveal_secrets")
                check_refs(out.get("give_items"), items, f"{bw}.give_items")
                if out.get("give_items"):
                    for it_id in out.get("give_items") or []:
                        if it_id not in (obj.get("contents") or []):
                            p.append(f"{bw}.give_items: {it_id!r} is not in objects.{oid}.contents")
                if not isinstance(out.get("noise", False), bool):
                    p.append(f"{bw}.noise must be true or false")
                if not isinstance(out.get("links", []), list):
                    p.append(f"{bw}.links must be a list")
                    continue
                for li, link in enumerate(out.get("links") or []):
                    lw = f"{bw}.links[{li}]"
                    tgt = objects.get(link.get("object_id")) if isinstance(link, dict) else None
                    if tgt is None:
                        p.append(f"{lw}.object_id does not name an object")
                        continue
                    if link.get("object_id") == oid:
                        p.append(f"{lw} links the object to itself")
                    tgt_states = _Set(s.get("id") for s in tgt.get("states") or [] if isinstance(s, dict) and isinstance(s.get("id"), str))
                    if link.get("set_state") not in tgt_states:
                        p.append(f"{lw}.set_state is not a state of {link.get('object_id')!r}")
                    for s in link.get("from_states") or []:
                        if s not in tgt_states:
                            p.append(f"{lw}.from_states names unknown state {s!r}")
            if mode == "damage" and act.get("on_break") in state_ids:
                for s in frm:
                    edges.setdefault(s, set()).add(act["on_break"])

    runnable = _reachability(objects, p)

    # Cast and encounters --------------------------------------------------------
    for cid, c in cast.items():
        where = f"cast.{cid}"
        text_ok(c.get("name"), f"{where}.name", required=True)
        text_ok(c.get("story"), f"{where}.story")
        if not isinstance(c.get("monster"), str) or not c["monster"].strip():
            p.append(f"{where}.monster must name an SRD monster slug")
        if c.get("side") not in CAST_SIDES:
            p.append(f"{where}.side must be one of {CAST_SIDES}")
        if c.get("room") not in rooms:
            p.append(f"{where}.room {c.get('room')!r} is not a room")
        check_pos(c.get("pos"), f"{where}.pos")
        check_refs(c.get("talk_reveals"), secrets, f"{where}.talk_reveals")
    for eid, enc in encounters.items():
        where = f"encounters.{eid}"
        if enc.get("room") not in rooms:
            p.append(f"{where}.room is not a room")
        trig = enc.get("trigger") or {}
        if not isinstance(trig, dict) or trig.get("type") not in TRIGGERS:
            p.append(f"{where}.trigger.type must be one of {TRIGGERS}")
        elif trig["type"] == "enter_room" and trig.get("room", enc.get("room")) not in rooms:
            p.append(f"{where}.trigger.room is not a room")
        elif trig["type"] == "object" and trig.get("object_id") not in objects:
            p.append(f"{where}.trigger.object_id is not an object")
        elif trig["type"] == "talk" and trig.get("cast_id") not in cast:
            p.append(f"{where}.trigger.cast_id is not in cast")
        ids = enc.get("cast_ids")
        if not isinstance(ids, list) or not ids:
            p.append(f"{where}.cast_ids must be a non-empty list")
        else:
            check_refs(ids, cast, f"{where}.cast_ids")
        if "max_rounds" in enc and (not _is_int(enc["max_rounds"]) or not 1 <= enc["max_rounds"] <= 50):
            p.append(f"{where}.max_rounds must be 1..50")
        if enc.get("on_victory") is not None and enc.get("on_victory") not in resolutions:
            p.append(f"{where}.on_victory is not a resolution")

    # Story: hook, arc, choices, resolutions (PROVISIONAL) -------------------------
    text_ok(raw.get("hook"), "hook", required=True)
    if raw.get("public_intro") is not None and (why := _public_text_problem(raw, raw["public_intro"])):
        p.append(f"public_intro {why}")
    arc = raw.get("arc")
    stage_ids: set[str] = set()
    if not isinstance(arc, dict) or not _is_id(arc.get("id")):
        p.append("arc must be an object with a slug id")
    else:
        for k, st in enumerate(arc.get("stages") or []):
            if not isinstance(st, dict) or not _is_id(st.get("id")):
                p.append(f"arc.stages[{k}] needs a slug id")
                continue
            stage_ids.add(st["id"])
            text_ok(st.get("name"), f"arc.stages.{st['id']}.name", required=True)
        if arc.get("start_stage") not in stage_ids:
            p.append("arc.start_stage must be one of arc.stages")
    for chid, ch in choices.items():
        where = f"choices.{chid}"
        text_ok(ch.get("prompt"), f"{where}.prompt", required=True)
        if ch.get("room") is not None and ch.get("room") not in rooms:
            p.append(f"{where}.room is not a room")
        opts = ch.get("options")
        if not isinstance(opts, list) or len(opts) < 2:
            p.append(f"{where}.options needs at least two options")
            continue
        seen_opt: set[str] = set()
        for k, opt in enumerate(opts):
            if not isinstance(opt, dict) or not _is_id(opt.get("id")):
                p.append(f"{where}.options[{k}] needs a slug id")
                continue
            if opt["id"] in seen_opt:
                p.append(f"{where}.options: duplicate {opt['id']!r}")
            seen_opt.add(opt["id"])
            text_ok(opt.get("label"), f"{where}.options.{opt['id']}.label", required=True)
            if opt.get("resolution") is not None and opt.get("resolution") not in resolutions:
                p.append(f"{where}.options.{opt['id']}.resolution is not a resolution")
    for rid, res in resolutions.items():
        if res.get("outcome") not in OUTCOMES:
            p.append(f"resolutions.{rid}.outcome must be one of {OUTCOMES}")
        text_ok(res.get("text"), f"resolutions.{rid}.text")

    # Secrets: critical ones need two reveal paths and a fallback (MF3) ----------------
    paths: dict[str, int] = {}
    for oid, obj in objects.items():
        for act in obj.get("actions") or []:
            if not isinstance(act, dict) or (oid, act.get("id")) not in runnable:
                continue
            for branch in ("on_success", "on_failure"):
                out = act.get(branch)
                for sid in (out.get("reveal_secrets") if isinstance(out, dict) else None) or []:
                    if isinstance(sid, str):
                        paths[sid] = paths.get(sid, 0) + 1
    for c in cast.values():
        for sid in c.get("talk_reveals") or []:
            if isinstance(sid, str):
                paths[sid] = paths.get(sid, 0) + 1
    for sid, sec in secrets.items():
        where = f"secrets.{sid}"
        if not isinstance(sec.get("critical", False), bool):
            p.append(f"{where}.critical must be true or false")
        fb = sec.get("fallback")
        if fb is not None:
            if not isinstance(fb, dict) or fb.get("trigger") not in SECRET_FALLBACKS:
                p.append(f"{where}.fallback.trigger must be one of {SECRET_FALLBACKS}")
            elif fb["trigger"] == "enter_room" and fb.get("room") not in rooms:
                p.append(f"{where}.fallback.room is not a room")
            elif fb["trigger"] == "choice" and fb.get("choice") not in choices:
                p.append(f"{where}.fallback.choice is not a choice")
        if sec.get("critical") is True:
            if paths.get(sid, 0) < 2:
                p.append(f"{where} is critical but has {paths.get(sid, 0)} reveal path(s); it needs at least 2")
            if fb is None:
                p.append(f"{where} is critical but has no fallback")

    # Endings: every resolution is reachable from something (MF4) ------------------
    endings = raw.get("endings")
    referenced: set[str] = set()
    if not isinstance(endings, dict):
        p.append("endings must be an object with on_retreat and on_defeat")
    else:
        for key, outcome in (("on_retreat", "retreat"), ("on_defeat", "defeat")):
            rid = endings.get(key)
            if rid not in resolutions:
                p.append(f"endings.{key} must name a resolution")
            else:
                referenced.add(rid)
                if resolutions[rid].get("outcome") != outcome:
                    p.append(f"endings.{key} must name a resolution with outcome {outcome!r}")
        for key in endings:
            if key not in ("on_retreat", "on_defeat"):
                p.append(f"endings.{key} is not a known ending")
    for ch in choices.values():
        for opt in ch.get("options") or []:
            if isinstance(opt, dict) and isinstance(opt.get("resolution"), str):
                referenced.add(opt["resolution"])
    for enc in encounters.values():
        if isinstance(enc.get("on_victory"), str):
            referenced.add(enc["on_victory"])
    for rid in resolutions:
        if rid not in referenced:
            p.append(f"resolutions.{rid} is never used (no choice option, encounter or ending names it)")

    # Prefabs and start -----------------------------------------------------------
    for pid, pf in prefabs.items():
        text_ok(pf.get("name"), f"prefabs.{pid}.name", required=True)
        if not isinstance(pf.get("spec"), dict):
            p.append(f"prefabs.{pid}.spec must be a character spec object")
        check_refs(pf.get("items"), items, f"prefabs.{pid}.items")
    start = raw.get("start")
    if not isinstance(start, dict) or start.get("room") not in rooms:
        p.append("start.room must be a room")
    else:
        spots = start.get("positions")
        max_party = settings.get("max_party", 4) if _is_int(settings.get("max_party")) else 4
        if not isinstance(spots, list) or len(spots) < max_party:
            p.append("start.positions must list one spot per party seat (settings.max_party)")
        else:
            seen_spots: set[tuple[int, int]] = set()
            for k, sp in enumerate(spots):
                pt = check_pos(sp, f"start.positions[{k}]")
                if pt is not None:
                    if pt in seen_spots:
                        p.append(f"start.positions[{k}] repeats {pt}")
                    seen_spots.add(pt)


def _reachability(objects: dict[str, dict[str, Any]], p: list[str]) -> set[tuple[str, str]]:
    """Fixed point over every object's states (MF2). A state is reachable if it is the
    start state, the result of a runnable action of that object, or the result of a link
    fired by a runnable action of another object. Returns the runnable (object, action) pairs
    and reports every action that can never run."""
    reach: dict[str, _Set] = {}
    for oid, obj in objects.items():
        st = obj.get("start_state")
        reach[oid] = _Set({st} if isinstance(st, str) else set())
    runnable: set[tuple[str, str]] = set()
    changed = True
    while changed:
        changed = False

        def add(oid: str, state: Any) -> None:
            nonlocal changed
            if isinstance(state, str) and oid in reach and state not in reach[oid]:
                reach[oid].add(state)
                changed = True

        for oid, obj in objects.items():
            for act in obj.get("actions") or []:
                if not isinstance(act, dict) or not isinstance(act.get("id"), str):
                    continue
                frm = act.get("from_states")
                if not isinstance(frm, list) or not any(s in reach[oid] for s in frm):
                    continue
                runnable.add((oid, act["id"]))
                if act.get("resolve") == "damage":
                    add(oid, act.get("on_break"))
                for branch in ("on_success", "on_failure"):
                    out = act.get(branch)
                    if not isinstance(out, dict):
                        continue
                    add(oid, out.get("set_state"))
                    links = out.get("links")
                    for link in links if isinstance(links, list) else []:
                        if not isinstance(link, dict):
                            continue
                        tgt = link.get("object_id")
                        if not isinstance(tgt, str) or tgt not in reach:
                            continue
                        srcs = link.get("from_states")
                        if srcs is None or (isinstance(srcs, list) and any(x in reach[tgt] for x in srcs)):
                            add(tgt, link.get("set_state"))
    for oid, obj in objects.items():
        for act in obj.get("actions") or []:
            if isinstance(act, dict) and isinstance(act.get("id"), str) and (oid, act["id"]) not in runnable:
                if isinstance(act.get("from_states"), list):
                    p.append(f"objects.{oid}.actions.{act['id']} can never run: no from_state is reachable")
    return runnable


def load_module(source: str | Path | dict[str, Any]) -> dict[str, Any]:
    """Load and validate a module from a path, a JSON string, or a dict. Returns a deep copy."""
    if isinstance(source, dict):
        raw = copy.deepcopy(source)
    else:
        text = Path(source).read_text(encoding="utf-8") if isinstance(source, Path) or not str(source).lstrip().startswith("{") else str(source)
        try:
            raw = json.loads(text)
        except ValueError as exc:
            raise ModuleError([f"not valid JSON: {exc}"]) from exc
    problems = validate_module(raw)
    if problems:
        raise ModuleError(problems)
    raw.setdefault("settings", {})
    raw["settings"].setdefault("shared_memory", True)
    raw["settings"].setdefault("sight_range_ft", 120)
    raw["settings"].setdefault("max_party", 4)
    raw["settings"].setdefault("min_party", 1)
    return raw


def load_fixture() -> dict[str, Any]:
    """The original I1/I2 test module (no third-party text or names)."""
    return load_module(FIXTURE_MODULE)


def player_safe_object_fields() -> tuple[str, ...]:
    """Object fields a player payload may carry. Everything else (story, contents, links,
    hidden flags, DCs) stays DM scope."""
    return ("id", "kind", "pos", "name")


__all__ = [
    "MODULE_SCHEMA",
    "FIXTURE_MODULE",
    "ModuleError",
    "validate_module",
    "load_module",
    "load_fixture",
    "room_cells",
    "wall_cells",
    "room_of",
    "object_state_flags",
    "engine_terrain",
    "player_safe_object_fields",
    "PUBLIC_TEXT_MAX",
    "PUBLIC_TEXT_WINDOW",
    "public_text",
    "engine_module",
    "dm_texts",
]
