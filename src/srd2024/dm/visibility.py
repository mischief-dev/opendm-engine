"""Visibility service: per-viewer fog of war for AI DM exploration (#221, WP1).

v1 is line of sight only. Light, darkness, darkvision, partial-cover detail and hidden
creature detection are deferred.

Rules (docs: skills/srd-2024/SKILL.md, "AI DM visibility"):

- Tiles are the 5-ft cells inside `map.bounds`, named by `contracts.tile_id`.
- A target tile is *visible* to a viewer iff the engine's
  `has_line_of_sight(viewer_pos, tile_pos, engine_terrain(module, object_states))` holds
  and the Chebyshev distance in feet (the engine's `distance_ft`) is at most
  `settings.sight_range_ft`. That includes wall tiles as targets: a ray that reaches a
  wall shows its face. Objects whose current state blocks sight (closed doors) are walls.
  The ray here is an integer-exact walk that gives the same answer as the engine's
  rational raycast (center to center, corner-pair blocking); a property test checks it.
- A blinded viewer, or one at 0 HP or unconscious, sees nothing (it still gets its own
  token).
- Per-viewer tile states are hidden, remembered and visible, and they are monotonic: a
  tile once seen never goes back to hidden. With `settings.shared_memory` (default on),
  the whole party shares one memory (seen tiles and last-known object states). Off, each
  viewer keeps its own.
- Tokens are shown only on tiles the viewer sees now. Party tokens carry hp/hp_max;
  enemy and neutral tokens carry an `hp_band` only.
- `tiles_changed` lists already-known tiles whose terrain/blocks flags changed (a door
  seen opening or closing). Flags follow the memory group's last-known object state, so a
  remembered door keeps its last-known flags until the group sees it again.
- Objects are listed once their tile has been seen (by the viewer's memory group), never
  when `hidden: true`, and keep their last-known state until the tile is seen again.
- `"table"` is a player-safe viewer: the union of what the party sees now plus everything
  any member has seen. `dm_snapshot()` is DM scope and must never reach a player.

The service owns no mechanics, rolls nothing, and is deterministic: the same sequence of
calls gives byte-identical `json.dumps(to_state(), sort_keys=True)`.
"""

from __future__ import annotations

import copy
from typing import Any

from .contracts import TILE_FT, MapSnapshot, ObjectView, PartyTokenView, Tile, TokenView, VisibilityDelta, tile_id
from .contracts import hp_band as _contract_hp_band
from .module import engine_terrain, room_cells

TABLE_VIEWER = "table"
STATE_SCHEMA = "srd2024.dm.visibility/1"
BLIND_CONDITIONS = frozenset({"blinded", "unconscious"})
DEFAULT_SIGHT_RANGE_FT = 120
_CACHE_MAX = 1024
_SIDES = ("party", "enemy", "neutral")

Cell = tuple[int, int]  # tile index (feet // 5)


# ---------------------------------------------------------------------------
# Integer-exact line of sight (same answer as engine.combat.has_line_of_sight)
# ---------------------------------------------------------------------------


def ray_clear(ax: int, ay: int, bx: int, by: int, walls: set[Cell] | frozenset[Cell]) -> bool:
    """Line of sight between tile indices `(ax, ay)` and `(bx, by)`.

    Walks the center-to-center segment cell by cell. The i-th vertical grid line is
    crossed at t = (2i-1)/(2dx) and the j-th horizontal one at t = (2j-1)/(2dy); comparing
    `(2i-1)*dy` with `(2j-1)*dx` orders the crossings exactly. Equal values mean the ray
    passes through a grid vertex: the two cells flanking that vertex block only together
    (the engine's corner pair). Any wall cell strictly between origin and target blocks.
    """
    if ax == bx and ay == by:
        return True
    dx, dy = bx - ax, by - ay
    sx = 1 if dx > 0 else -1
    sy = 1 if dy > 0 else -1
    dx, dy = abs(dx), abs(dy)
    cx, cy = ax, ay
    if dx == 0 or dy == 0:
        for _ in range((dx or dy) - 1):
            if dx:
                cx += sx
            else:
                cy += sy
            if (cx, cy) in walls:
                return False
        return True
    i = j = 1
    while True:
        lx = (2 * i - 1) * dy
        ly = (2 * j - 1) * dx
        if lx < ly:
            cx += sx
            i += 1
        elif ly < lx:
            cy += sy
            j += 1
        else:
            if (cx + sx, cy) in walls and (cx, cy + sy) in walls:
                return False
            cx += sx
            cy += sy
            i += 1
            j += 1
        if cx == bx and cy == by:
            return True
        if (cx, cy) in walls:
            return False


def _cell_of(pos: Any) -> Cell | None:
    try:
        return int(pos["x"]) // TILE_FT, int(pos["y"]) // TILE_FT
    except (KeyError, TypeError, ValueError):
        return None


def _tid(c: Cell) -> str:
    return f"{c[0] * TILE_FT},{c[1] * TILE_FT}"


def _cell_of_tid(tid: str) -> Cell | None:
    xs, sep, ys = str(tid).partition(",")
    if not sep:
        return None
    try:
        x, y = int(xs), int(ys)
    except ValueError:
        return None
    if x % TILE_FT or y % TILE_FT:
        return None
    return x // TILE_FT, y // TILE_FT


def _xy(raw: Any) -> Cell | None:
    if isinstance(raw, dict):
        return _cell_of(raw)
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        try:
            return int(raw[0]) // TILE_FT, int(raw[1]) // TILE_FT
        except (TypeError, ValueError):
            return None
    return None


def _int_or_none(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def hp_band(hp: Any, hp_max: Any) -> str:
    """`contracts.hp_band` that tolerates missing or malformed numbers (unhurt then)."""
    h = _int_or_none(hp)
    if h is None:
        return "unhurt"
    m = _int_or_none(hp_max)
    return _contract_hp_band(h, h if m is None else m)


def _cell_sort(c: Cell) -> tuple[int, int]:
    return c[1], c[0]  # reading order: row, then column


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class VisibilityService:
    """Fog of war for one module and one party. See the module docstring for the rules."""

    def __init__(self, module: dict, party_ids: list[str]):
        self.module = module
        self.party_ids: list[str] = [str(p) for p in dict.fromkeys(party_ids)]
        settings = module.get("settings") or {}
        self.shared_memory = bool(settings.get("shared_memory", True))
        try:
            self.sight_range_ft = int(settings.get("sight_range_ft", DEFAULT_SIGHT_RANGE_FT))
        except (TypeError, ValueError):
            self.sight_range_ft = DEFAULT_SIGHT_RANGE_FT
        self._range_cells = self.sight_range_ft // TILE_FT

        m = module.get("map") or {}
        b = m.get("bounds") or {}
        self.bounds = {k: int(b.get(k, 0)) for k in ("min_x", "min_y", "max_x", "max_y")}
        self._x0, self._y0 = self.bounds["min_x"] // TILE_FT, self.bounds["min_y"] // TILE_FT
        self._x1, self._y1 = self.bounds["max_x"] // TILE_FT, self.bounds["max_y"] // TILE_FT
        self._cells: list[Cell] = [
            (x, y) for y in range(self._y0, self._y1 + 1) for x in range(self._x0, self._x1 + 1)
        ]
        self._cell_set = frozenset(self._cells)

        # Static tile data.
        self._static_walls = {c for c in (_xy(w) for w in m.get("walls") or []) if c is not None}
        self._difficult = {c for c in (_xy(d) for d in m.get("difficult_terrain") or []) if c is not None}
        self._cover: dict[Cell, str] = {}
        for cv in m.get("cover") or []:
            c = _xy(cv)
            kind = str((cv or {}).get("kind") or "").strip().lower() if isinstance(cv, dict) else ""
            if c is not None and kind in ("half", "three_quarters"):
                if self._cover.get(c) != "three_quarters":
                    self._cover[c] = kind
        # Same answer as module.room_of (first room listing the cell wins), precomputed.
        self._room: dict[Cell, str] = {}
        for room in module.get("rooms") or []:
            for x, y in room_cells(room):
                self._room.setdefault((x // TILE_FT, y // TILE_FT), str(room["id"]))

        # Objects.
        self._objects: dict[str, dict[str, Any]] = {}
        self._obj_at: dict[Cell, list[str]] = {}
        for obj in module.get("objects") or []:
            oid = str(obj.get("id"))
            c = _xy(obj.get("pos"))
            if c is None:
                continue
            self._objects[oid] = obj
            self._obj_at.setdefault(c, []).append(oid)

        # Dynamic state.
        self.event_id = 0
        self.turn = 0
        self.object_states: dict[str, str] = {
            oid: str(o.get("start_state")) for oid, o in sorted(self._objects.items())
        }
        self.tokens: dict[str, dict[str, Any]] = {}
        self._walls: frozenset[Cell] = frozenset()
        self._terrain_walls()
        # Memory groups: "party" (shared) or one per viewer; plus the table.
        # Each group: {"seen": set[Cell], "known": {object_id: last-known state}}.
        self._groups: dict[str, dict[str, Any]] = {}
        for gid in self._group_ids():
            self._groups[gid] = {"seen": set(), "known": {}}
        self._visible: dict[str, frozenset[Cell]] = {v: frozenset() for v in self._viewers()}
        self._last: dict[str, dict[str, Any]] = {}
        self._cache: dict[tuple[Cell, frozenset[Cell]], frozenset[Cell]] = {}
        for v in self._viewers():
            self._last[v] = self._view(v)

    # -- groups --------------------------------------------------------------

    def _viewers(self) -> list[str]:
        return [*self.party_ids, TABLE_VIEWER]

    def _group_ids(self) -> list[str]:
        base = ["party"] if self.shared_memory else list(self.party_ids)
        return [*base, TABLE_VIEWER]

    def _group_of(self, viewer_id: str) -> str:
        if viewer_id == TABLE_VIEWER:
            return TABLE_VIEWER
        return "party" if self.shared_memory else viewer_id

    # -- terrain and sight ---------------------------------------------------

    def _terrain_walls(self) -> frozenset[Cell]:
        terrain = engine_terrain(self.module, self.object_states)
        self._walls = frozenset(c for c in (_xy(w) for w in terrain.get("walls") or []) if c is not None)
        return self._walls

    def sight_from(self, pos: dict) -> frozenset[Cell]:
        """Tiles (as indices) in line of sight and range of `pos`, for the current terrain."""
        o = _cell_of(pos)
        if o is None:
            return frozenset()
        key = (o, self._walls)
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        walls = self._walls
        r = self._range_cells
        ox, oy = o
        out = []
        for y in range(max(self._y0, oy - r), min(self._y1, oy + r) + 1):
            for x in range(max(self._x0, ox - r), min(self._x1, ox + r) + 1):
                if ray_clear(ox, oy, x, y, walls):
                    out.append((x, y))
        res = frozenset(out)
        if len(self._cache) >= _CACHE_MAX:
            self._cache.pop(next(iter(self._cache)))
        self._cache[key] = res
        return res

    def _blind(self, tok: dict[str, Any]) -> bool:
        conds = {str(c).strip().lower() for c in tok.get("conditions") or []}
        if conds & BLIND_CONDITIONS:
            return True
        hp = _int_or_none(tok.get("hp"))
        return hp is not None and hp <= 0

    def _compute_visible(self, viewer_id: str) -> frozenset[Cell]:
        tok = self.tokens.get(viewer_id)
        if not tok or self._blind(tok):
            return frozenset()
        if _cell_of(tok.get("pos")) not in self._cell_set:
            return frozenset()
        return self.sight_from(tok["pos"])

    # -- views ---------------------------------------------------------------

    def _tile(self, c: Cell, known: dict[str, str], *, dm: bool = False) -> Tile:
        """Tile as `known` describes it. Player views (dm=False) see only objects in the
        viewer's memory group `known` that aren't hidden, at their last-known state; any
        other object reads as absent (map terrain only, flags false). Never live state.
        `dm=True` (DM scope only) includes hidden objects."""
        door = False
        obj_blocks = False
        for oid in self._obj_at.get(c, ()):
            obj = self._objects[oid]
            if obj.get("hidden") and not dm:
                continue
            state = known.get(oid)
            if state is None:
                continue
            if obj.get("kind") == "door":
                door = True
            for st in obj.get("states") or []:
                if st.get("id") == state and (st.get("blocks_sight") or st.get("blocks_move")):
                    obj_blocks = True
        if c in self._static_walls:
            terrain = "wall"
        elif door:
            terrain = "door"
        elif c in self._difficult:
            terrain = "difficult"
        else:
            terrain = "floor"
        blocks = c in self._static_walls or obj_blocks
        return {
            "id": _tid(c),
            "pos": {"x": c[0] * TILE_FT, "y": c[1] * TILE_FT},
            "terrain": terrain,
            "blocks_sight": blocks,
            "blocks_move": blocks,
            "cover": self._cover.get(c, "none"),  # type: ignore[typeddict-item]
            "light": "bright",
            "room_id": self._room.get(c),
        }

    def _token_view(self, tok: dict[str, Any]) -> TokenView | PartyTokenView:
        """Every token carries `hp_band`. Only party tokens (side "party", or a party id)
        carry `hp` and `hp_max`; enemy and neutral tokens never carry a numeric field
        (`contracts.TOKEN_NUMERIC_FIELDS`)."""
        tid = str(tok.get("id"))
        side = tok.get("side") if tok.get("side") in _SIDES else "neutral"
        if tid in self.party_ids:
            side = "party"
        view: dict[str, Any] = {
            "id": tid,
            "pos": {"x": int(tok["pos"]["x"]), "y": int(tok["pos"]["y"])},
            "detail": "full",
            "side": side,
        }
        if tok.get("name") is not None:
            view["name"] = str(tok["name"])
        view["hp_band"] = hp_band(tok.get("hp"), tok.get("hp_max"))
        if side == "party":
            hp = _int_or_none(tok.get("hp"))
            hp_max = _int_or_none(tok.get("hp_max"))
            if hp is None:
                hp = hp_max if hp_max is not None else 0
            view["hp"] = hp
            view["hp_max"] = hp_max if hp_max is not None else hp
        view["conditions"] = sorted({str(c) for c in tok.get("conditions") or []})
        return view  # type: ignore[return-value]

    def _object_view(self, oid: str, state: str) -> ObjectView:
        obj = self._objects[oid]
        acts = [
            str(a.get("id"))
            for a in obj.get("actions") or []
            if isinstance(a, dict) and state in (a.get("from_states") or [])
        ]
        return {
            "id": oid,
            "kind": obj.get("kind"),
            "pos": {"x": int(obj["pos"]["x"]), "y": int(obj["pos"]["y"])},
            "state": state,
            "name": str(obj.get("name") or ""),
            "actions": acts,
        }

    def _view(self, viewer_id: str) -> dict[str, Any]:
        """The viewer's current derived view: visible and remembered cells, tokens, objects."""
        visible = self._visible.get(viewer_id, frozenset())
        group = self._groups[self._group_of(viewer_id)]
        remembered = frozenset(group["seen"]) - visible
        tokens: dict[str, TokenView] = {}
        for tid in sorted(self.tokens):
            tok = self.tokens[tid]
            c = _cell_of(tok.get("pos"))
            if c in visible or tid == viewer_id:
                tokens[tid] = self._token_view(tok)
        objects: dict[str, ObjectView] = {}
        for oid in sorted(group["known"]):
            objects[oid] = self._object_view(oid, group["known"][oid])
        # Signatures of known object tiles (the only tiles whose flags can change), at the
        # memory group's last-known object states.
        tiles: dict[Cell, tuple[Any, ...]] = {}
        for c in self._obj_at:
            if c in visible or c in remembered:
                t = self._tile(c, group["known"])
                tiles[c] = (t["terrain"], t["blocks_sight"], t["blocks_move"])
        return {"visible": visible, "remembered": remembered, "tokens": tokens, "objects": objects, "tiles": tiles}

    def _absorb(self) -> None:
        """Fold every viewer's current sight into the memory groups (monotonic)."""
        for v in self.party_ids:
            vis = self._visible[v]
            if not vis:
                continue
            for gid in (self._group_of(v), TABLE_VIEWER):
                g = self._groups[gid]
                g["seen"].update(vis)
                for c in vis:
                    for oid in self._obj_at.get(c, ()):
                        if not self._objects[oid].get("hidden"):
                            g["known"][oid] = self.object_states[oid]
        tvis: set[Cell] = set()
        for v in self.party_ids:
            tvis |= self._visible[v]
        self._visible[TABLE_VIEWER] = frozenset(tvis)

    def _deltas(self, event_id: int, turn: int) -> dict[str, VisibilityDelta]:
        out: dict[str, VisibilityDelta] = {}
        for v in self._viewers():
            prev = self._last[v]
            cur = self._view(v)
            self._last[v] = cur
            group = self._groups[self._group_of(v)]
            nv = sorted(cur["visible"] - prev["visible"], key=_cell_sort)
            nr = sorted(cur["remembered"] - prev["remembered"], key=_cell_sort)
            appeared = [cur["tokens"][t] for t in cur["tokens"] if t not in prev["tokens"]]
            moved = [cur["tokens"][t] for t in cur["tokens"] if t in prev["tokens"] and prev["tokens"][t] != cur["tokens"][t]]
            gone = [t for t in prev["tokens"] if t not in cur["tokens"]]
            o_app = [cur["objects"][o] for o in cur["objects"] if o not in prev["objects"]]
            o_chg = [cur["objects"][o] for o in cur["objects"] if o in prev["objects"] and prev["objects"][o] != cur["objects"][o]]
            tc = sorted(
                (c for c in cur["tiles"] if c in prev["tiles"] and prev["tiles"][c] != cur["tiles"][c]),
                key=_cell_sort,
            )
            if not (nv or nr or tc or appeared or moved or gone or o_app or o_chg):
                continue
            out[v] = {
                "viewer_id": v,
                "event_id": int(event_id),
                "turn": int(turn),
                "newly_visible": [self._tile(c, group["known"]) for c in nv],
                "newly_remembered": [_tid(c) for c in nr],
                "tiles_changed": [self._tile(c, group["known"]) for c in tc],
                "tokens_appeared": appeared,
                "tokens_moved": moved,
                "tokens_disappeared": gone,
                "objects_appeared": o_app,
                "objects_changed": o_chg,
            }
        return out

    # -- public API ----------------------------------------------------------

    def update(
        self, *, event_id: int, turn: int, tokens: list[dict], object_states: dict[str, str]
    ) -> dict[str, VisibilityDelta]:
        """Apply one committed engine event. `tokens` lists EVERY creature on the map;
        `object_states` maps object id -> state (missing ids keep their current state).
        Returns `{viewer_id: VisibilityDelta}` for viewers whose view changed, including
        `"table"`. Viewers with no change get no entry.
        """
        new_tokens: dict[str, dict[str, Any]] = {}
        for tok in tokens or []:
            if not isinstance(tok, dict) or tok.get("id") is None or _cell_of(tok.get("pos")) is None:
                continue
            new_tokens[str(tok["id"])] = copy.deepcopy(tok)
        states_changed = False
        for oid, st in (object_states or {}).items():
            if oid in self._objects and self.object_states.get(oid) != str(st):
                self.object_states[oid] = str(st)
                states_changed = True
        if states_changed:
            self._terrain_walls()
        old_tokens = self.tokens
        self.tokens = dict(sorted(new_tokens.items()))
        self.event_id = int(event_id)
        self.turn = int(turn)
        # Recompute sight only for viewers whose inputs changed (position, blindness, or
        # terrain). Everyone else keeps their set; token and memory diffs cover the rest.
        for v in self.party_ids:
            o, n = old_tokens.get(v), self.tokens.get(v)
            same = (
                not states_changed
                and o is not None
                and n is not None
                and _cell_of(o.get("pos")) == _cell_of(n.get("pos"))
                and self._blind(o) == self._blind(n)
            )
            if not same:
                self._visible[v] = self._compute_visible(v)
        self._absorb()
        return self._deltas(self.event_id, self.turn)

    def reveal(self, viewer_ids: list[str], tile_ids: list[str], event_id: int) -> dict[str, VisibilityDelta]:
        """Non-visual reveal (a found map): those tiles become remembered (layout only;
        objects on them stay unlisted until seen). Unknown viewers and tiles are ignored."""
        cells = [c for c in (_cell_of_tid(t) for t in tile_ids or []) if c in self._cell_set]
        if cells:
            groups = {self._group_of(v) for v in viewer_ids or [] if v in self.party_ids}
            if groups:
                groups.add(TABLE_VIEWER)
            for gid in sorted(groups):
                self._groups[gid]["seen"].update(cells)
        self.event_id = max(self.event_id, int(event_id))
        return self._deltas(int(event_id), self.turn)

    def _snapshot(self, viewer_id: str) -> MapSnapshot:
        view = self._view(viewer_id)
        known = self._groups[self._group_of(viewer_id)]["known"]
        vis = {c: "visible" for c in view["visible"]}
        vis.update({c: "remembered" for c in view["remembered"]})
        order = sorted(vis, key=_cell_sort)
        return {
            "viewer_id": viewer_id,
            "event_id": self.event_id,
            "turn": self.turn,
            "bounds": dict(self.bounds),
            "tiles": [self._tile(c, known) for c in order],
            "visibility": {_tid(c): vis[c] for c in order},  # type: ignore[misc]
            "tokens": list(view["tokens"].values()),
            "objects": list(view["objects"].values()),
        }

    def snapshot(self, viewer_id: str) -> MapSnapshot:
        """Full player-safe state for one party member (or "table"), for join/reconnect."""
        if viewer_id != TABLE_VIEWER and viewer_id not in self.party_ids:
            raise KeyError(f"unknown viewer {viewer_id!r}")
        return self._snapshot(viewer_id)

    def table_snapshot(self) -> MapSnapshot:
        return self._snapshot(TABLE_VIEWER)

    def dm_snapshot(self) -> dict:
        """DM SCOPE ONLY. Everything: all tiles, all tokens with numbers, all objects with
        their current state and hidden flag, and every viewer's player snapshot. Never send
        this to a player."""
        all_known = {oid: st for oid, st in self.object_states.items()}
        return {
            "scope": "dm",
            "event_id": self.event_id,
            "turn": self.turn,
            "bounds": dict(self.bounds),
            "tiles": [self._tile(c, all_known, dm=True) for c in self._cells],
            "tokens": [copy.deepcopy(t) for t in self.tokens.values()],
            "objects": [
                {**self._object_view(oid, self.object_states[oid]), "hidden": bool(self._objects[oid].get("hidden"))}
                for oid in sorted(self._objects)
            ],
            "visible": {v: sorted(_tid(c) for c in self._visible[v]) for v in self._viewers()},
            "per_viewer": {v: self._snapshot(v) for v in self._viewers()},
        }

    def visible_tile_ids(self, viewer_id: str) -> set[str]:
        return {_tid(c) for c in self._visible.get(viewer_id, frozenset())}

    def can_see(self, viewer_id: str, pos: dict) -> bool:
        return _cell_of(pos) in self._visible.get(viewer_id, frozenset())

    def party_can_see(self, pos: dict) -> bool:
        return _cell_of(pos) in self._visible[TABLE_VIEWER]

    def seen_by_anyone(self, tile_id_: str) -> bool:
        return _cell_of_tid(tile_id_) in self._groups[TABLE_VIEWER]["seen"]

    def tile_state(self, viewer_id: str, tile_id_: str) -> str:
        """"visible" | "remembered" | "hidden" for one viewer and tile."""
        c = _cell_of_tid(tile_id_)
        if c in self._visible.get(viewer_id, frozenset()):
            return "visible"
        if c in self._groups[self._group_of(viewer_id)]["seen"]:
            return "remembered"
        return "hidden"

    # -- persistence ---------------------------------------------------------

    def to_state(self) -> dict:
        """JSON-able, deterministic. Visible sets are recomputed on load from the tokens."""
        return {
            "schema": STATE_SCHEMA,
            "module_id": self.module.get("id"),
            "party_ids": list(self.party_ids),
            "event_id": self.event_id,
            "turn": self.turn,
            "object_states": dict(sorted(self.object_states.items())),
            "tokens": [copy.deepcopy(self.tokens[t]) for t in sorted(self.tokens)],
            "memory": {
                gid: {
                    "seen": [_tid(c) for c in sorted(g["seen"], key=_cell_sort)],
                    "known": dict(sorted(g["known"].items())),
                }
                for gid, g in sorted(self._groups.items())
            },
        }

    @classmethod
    def from_state(cls, module: dict, state: dict) -> "VisibilityService":
        if state.get("schema") != STATE_SCHEMA:
            raise ValueError("not a visibility state")
        if state.get("module_id") != module.get("id"):
            raise ValueError("visibility state is for a different module")
        svc = cls(module, list(state.get("party_ids") or []))
        svc.event_id = int(state.get("event_id") or 0)
        svc.turn = int(state.get("turn") or 0)
        for oid, st in (state.get("object_states") or {}).items():
            if oid in svc._objects:
                svc.object_states[oid] = str(st)
        svc._terrain_walls()
        svc.tokens = {str(t["id"]): copy.deepcopy(t) for t in state.get("tokens") or []}
        svc.tokens = dict(sorted(svc.tokens.items()))
        for gid, g in (state.get("memory") or {}).items():
            if gid not in svc._groups:
                continue
            svc._groups[gid]["seen"] = {c for c in (_cell_of_tid(t) for t in g.get("seen") or []) if c is not None}
            svc._groups[gid]["known"] = {k: str(v) for k, v in (g.get("known") or {}).items() if k in svc._objects}
        for v in svc.party_ids:
            svc._visible[v] = svc._compute_visible(v)
        tvis: set[Cell] = set()
        for v in svc.party_ids:
            tvis |= svc._visible[v]
        svc._visible[TABLE_VIEWER] = frozenset(tvis)
        for v in svc._viewers():
            svc._last[v] = svc._view(v)
        return svc


__all__ = ["VisibilityService", "ray_clear", "hp_band", "TABLE_VIEWER", "STATE_SCHEMA"]
