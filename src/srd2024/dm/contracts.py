"""I1 contracts between the engine swarm and the DM layer (AI DM, #219 / #222).

This module is the frozen interface. The engine side (exploration loop, visibility
service, object resolution) produces these shapes, and the DM layer (narration, arc,
retreat, decision points) consumes them. Everything here is plain JSON-able data: the
types are `TypedDict`s, so a payload is an ordinary dict that `json.dumps` accepts as is.

Ground rules (docs/dm/CONTRACTS.md has the long form):

- The deterministic engine owns every mechanic. The DM layer narrates and keeps story
  state, but it never resolves an action, rolls dice, changes object state or computes
  visibility.
- Every engine event has a monotonic `event_id`. Hooks, deltas and narration all carry
  the `event_id` that caused them, so no consumer runs ahead of the engine.
- Player-facing payloads (`PlayerView`, `VisibilityDelta`, and hooks scoped to a
  viewer or the party) never contain a hidden tile, an unseen token, or a secret the
  party hasn't revealed. `DMView` and DM-scoped hooks are for the DM layer and admins
  only, and never reach a player.
- Positions are engine positions: feet, on a 5-ft grid (`{"x": 15, "y": 10}`). A tile is
  named by its 5-ft-aligned corner, and its id is `"x,y"` (see `tile_id`).

After I1, changes to this file go through CTO only. Additive fields are versioned by
`CONTRACTS_VERSION`. Version 2 is the post-freeze tightening: `ScoutIntent.toward_kind`,
the interact actor-id gate, and the closed `EngineEvent.type` set. Version 3 adds the
`llm` narrator mode and `NarrationLine.rev` (#253).
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal, TypedDict

try:  # Python 3.11+ has NotRequired in typing.
    from typing import NotRequired
except ImportError:  # pragma: no cover
    from typing_extensions import NotRequired  # type: ignore[assignment]

CONTRACTS_VERSION = 3

# ---------------------------------------------------------------------------
# Grid primitives
# ---------------------------------------------------------------------------

TILE_FT = 5


class Pos(TypedDict):
    """Engine position in feet, 5-ft aligned."""

    x: int
    y: int


def tile_id(pos: Pos | dict[str, Any]) -> str:
    """Canonical tile id `"x,y"` (feet) for the 5-ft square that holds `pos`."""
    x = (int(pos["x"]) // TILE_FT) * TILE_FT
    y = (int(pos["y"]) // TILE_FT) * TILE_FT
    return f"{x},{y}"


def parse_tile_id(tid: str) -> Pos:
    """Inverse of `tile_id`. Raises ValueError on a malformed id."""
    xs, sep, ys = str(tid).partition(",")
    if not sep:
        raise ValueError(f"bad tile id {tid!r}")
    x, y = int(xs), int(ys)
    if x % TILE_FT or y % TILE_FT:
        raise ValueError(f"tile id {tid!r} is not 5-ft aligned")
    return {"x": x, "y": y}


TileVisibility = Literal["hidden", "remembered", "visible"]
"""Per-viewer tile state. Monotonic: hidden -> remembered|visible, never back to hidden."""

CoverKind = Literal["none", "half", "three_quarters"]
LightLevel = Literal["bright", "dim", "dark"]  # v1 is always "bright"; light is deferred.


class Tile(TypedDict):
    """Static map tile as the client may see it (only for tiles that aren't hidden)."""

    id: str
    pos: Pos
    terrain: str  # "floor" | "wall" | "difficult" | "door" | ...
    blocks_sight: bool
    blocks_move: bool
    cover: CoverKind
    light: LightLevel
    room_id: str | None


# ---------------------------------------------------------------------------
# Modes, engine events, hooks
# ---------------------------------------------------------------------------

Mode = Literal["exploration", "combat", "ended"]

HOOK_TYPES: tuple[str, ...] = (
    "scene_enter",
    "encounter_start",
    "secret_revealed",
    "object_used",
    "arc_stage_changed",
    "choice_prompt",
    "resolution",
    "retreat",
    "party_status",
)
"""The frozen hook vocabulary. The engine emits all of these except `arc_stage_changed`
and `choice_prompt`. The DM layer emits those two, and only those two, through
`DMHookEmit`, so they get event ids and land in the trace like everything else. A
`choice_prompt` must name a module choice; the engine then opens it (PlayerView.open_choice)
and accepts `choose` intents for it. The engine never emits `choice_prompt` itself."""

HookScope = Literal["party", "viewer", "dm"]
"""Who may see a hook: `party` (every player), `viewer` (only the listed viewer ids),
or `dm` (DM layer and admins only, never sent to a player)."""


# Exploration events from dm/exploration.py `event()`, plus every type engine/combat.py
# emits (`_StepTracker.emit`, the shield don/doff ternary, and `heroic_inspiration_spent`).
# A refusal is an ObjectRejection, not an event: `object_rejected` is not in this set.
EXPLORATION_EVENT_TYPES: tuple[str, ...] = (
    "choice_made",
    "dm_hook",
    "mode_changed",
    "moved",
    "object_result",
    "retreated",
    "scouted",
    "session_started",
    "talked",
    "waited",
)
COMBAT_EVENT_TYPES: tuple[str, ...] = (
    "action_dash",
    "action_disengage",
    "action_dodge",
    "action_help",
    "action_skill",  # opendm CoS 5743: a check-resolved action (Hide, Search...) paid for
    "object_interaction",  # opendm COS-388: the free object interaction, or the Utilize action after it
    "attack_roll",
    "class_feature_used",
    "combatant_defeated",
    "combatant_died",
    "concentration_ended",
    "concentration_started",
    "condition_applied",
    "condition_ended",
    "condition_immune",
    "damage_applied",
    "death_burst",
    "death_save",
    "death_save_damage_failure",
    "effect_expired",
    "encounter_ended",
    "encounter_started",
    "feat_free_cast_used",
    "forced_movement",  # opendm COS-182: a spell's push on a failed save (Thunderwave)
    "healing_applied",
    "heroic_inspiration_spent",
    "initiative_rolled",
    "legendary_resistance_used",
    "mastery_skipped",
    "mastery_triggered",
    "monster_save_action",
    "moved",
    "multiattack",
    "multiattack_stopped",
    "opportunity_attack",
    "pc_stabilized",
    "pc_unconscious",
    "potent_cantrip",  # opendm COS-255: an Evoker's cantrip missed or was saved against, for half
    "rage_ended",
    "rage_extended",
    "reaction_parry",
    "relentless_endurance",
    "savage_attacker",
    "saving_throw",
    "shield_doffed",
    "shield_donned",
    "sneak_attack_triggered",
    "spell_attack_roll",
    "spell_blocked",
    "spell_cast",
    "spell_cast_narrative",
    "spell_damage_unresolved",
    "spell_target_blocked",
    "stood_up",
    "teleported",
    "temp_hp_applied",
    "turn_ended",
    "turn_started",
)
ENGINE_EVENT_TYPES: tuple[str, ...] = tuple(sorted(set(EXPLORATION_EVENT_TYPES) | set(COMBAT_EVENT_TYPES)))

EngineEventType = Enum(  # str enum: json.dumps writes the value, a plain string
    "EngineEventType",
    [(name.upper(), name) for name in ENGINE_EVENT_TYPES],
    type=str,
    module=__name__,
)
"""Closed set of `EngineEvent.type`. Members compare equal to their string values."""


class ContractError(ValueError):
    """An engine payload failed contract validation."""


class EngineEvent(TypedDict):
    """One committed engine event. `event_id` is monotonic per session, starting at 1.

    `type` is an `EngineEventType`. Traces store it as a plain string (the enum value),
    so replay stays byte-identical. `validate_engine_event` rejects any other string.
    """

    event_id: int
    turn: int  # exploration turn counter, or combat round while in combat
    mode: Mode
    type: EngineEventType
    actor_id: str | None
    data: dict[str, Any]


def validate_engine_event(event: Any) -> dict[str, Any]:
    """Return `event` unchanged when `type` is a known engine event type.

    Does not rewrite `type`, so a plain string stays a plain string. An unknown type,
    or a payload that isn't an object, raises `ContractError`.
    """
    if not isinstance(event, dict):
        raise ContractError("EngineEvent must be an object")
    et = event.get("type")
    if not isinstance(et, str):
        raise ContractError("unknown EngineEvent.type")
    try:
        EngineEventType(et)
    except ValueError:
        raise ContractError(f"unknown EngineEvent.type {et!r}") from None
    return event


class Hook(TypedDict):
    """A narration and story trigger derived from one engine event."""

    hook: str  # one of HOOK_TYPES
    event_id: int
    scope: HookScope
    viewer_ids: NotRequired[list[str]]  # required when scope == "viewer"
    payload: dict[str, Any]  # shape per hook type, see the *Payload types below


# Hook payloads ---------------------------------------------------------------


class SceneEnterPayload(TypedDict):
    room_id: str
    room_name: str
    entered_by: list[str]  # actor ids
    how: Literal["enter", "scout", "start"]
    visible_tile_ids: list[str]  # only the tiles in view at that moment
    visible_object_ids: list[str]
    visible_cast_ids: list[str]
    first_visit: bool


class EncounterStartPayload(TypedDict):
    encounter_id: str
    room_id: str
    trigger: Literal["enter_room", "object", "talk", "dm_choice", "manual"]
    party_ids: list[str]
    enemy_ids: list[str]  # only enemies visible to the party; hidden ones join at reveal


class SecretRevealedPayload(TypedDict):
    secret_id: str
    revealed_to: list[str]  # actor ids
    source: Literal["object", "talk", "scene", "dm"]
    source_id: str | None  # object id, cast id or room id
    # Story text stays in the module. The DM layer looks it up by secret_id (DM scope).


class PlayerDiceRoll(TypedDict):
    """A resolved roll as a player may see it: the die, the modifier, the total and the
    outcome. Never the DC, which stays DM scope even after resolution."""

    kind: Literal["check", "attack", "damage"]
    skill: NotRequired[str | None]
    rolls: list[int]
    modifier: int
    total: int
    success: NotRequired[bool | None]


class PlayerObjectResult(TypedDict):
    """The player-safe projection of an `ObjectResult`, built by `player_object_result`.

    It has no DC, no object HP, no linked effects (a linked object may be out of sight;
    its change reaches each viewer only through that viewer's own VisibilityDelta) and no
    hidden ids. `secrets_revealed` holds ids only, and only ones just revealed to this audience.
    """

    event_id: int
    actor_id: str
    object_id: str
    action: str
    success: bool
    state_before: str
    state_after: str
    rolls: list[PlayerDiceRoll]
    damage: int
    broke: bool  # the action took the object to its break state
    secrets_revealed: list[str]
    items_transferred: list["ItemTransfer"]
    noise: bool


class ObjectUsedPayload(TypedDict):
    """Party scope carries `PlayerObjectResult`. A DM-scope `object_used` hook for the same
    event carries the full `ObjectResult` under `result_dm`, and never reaches a player."""

    result: PlayerObjectResult
    result_dm: NotRequired["ObjectResult"]  # only on the DM-scope copy of the hook


class ArcStageChangedPayload(TypedDict):
    arc_id: str
    from_stage: str | None
    to_stage: str
    reason: str


class ChoiceOption(TypedDict):
    id: str
    label: str


class ChoicePromptPayload(TypedDict):
    choice_id: str
    prompt: str
    options: list[ChoiceOption]
    for_actor_ids: list[str]  # who may answer; empty means anyone in the party


class ResolutionPayload(TypedDict):
    resolution_id: str
    outcome: Literal["victory", "defeat", "retreat", "choice", "other"]
    summary_facts: dict[str, Any]


class RetreatPayload(TypedDict):
    actor_ids: list[str]
    via_exit: str | None  # exit id from the module, or None for a fled combat
    from_room: str | None
    complete: bool  # True when the whole conscious party has left


class PartyMember(TypedDict):
    id: str
    name: str
    hp: int
    hp_max: int
    temp_hp: int
    conditions: list[str]
    down: bool  # at 0 HP
    dead: bool
    seat: Literal["human", "ai"]


class PartyStatusPayload(TypedDict):
    members: list[PartyMember]
    mode: Mode
    room_id: str | None


HOOK_PAYLOADS: dict[str, type] = {
    "scene_enter": SceneEnterPayload,
    "encounter_start": EncounterStartPayload,
    "secret_revealed": SecretRevealedPayload,
    "object_used": ObjectUsedPayload,
    "arc_stage_changed": ArcStageChangedPayload,
    "choice_prompt": ChoicePromptPayload,
    "resolution": ResolutionPayload,
    "retreat": RetreatPayload,
    "party_status": PartyStatusPayload,
}


def hook_fact_keys(hook: str) -> frozenset[str]:
    """The stable set of payload keys for `hook`: what narration templates and the DM layer
    may rely on. A payload has exactly its required keys plus any of its optional ones."""
    t = HOOK_PAYLOADS[hook]
    return frozenset(t.__required_keys__ | t.__optional_keys__)  # type: ignore[attr-defined]


class DMHookEmit(TypedDict):
    """How the DM layer asks the engine to log `arc_stage_changed` or `choice_prompt`.

    The engine validates the hook type and scope, gives it the next event id, and records
    it in the trace. It changes no game state.
    """

    hook: Literal["arc_stage_changed", "choice_prompt"]
    scope: HookScope
    viewer_ids: NotRequired[list[str]]  # required when scope == "viewer"
    payload: dict[str, Any]


# ---------------------------------------------------------------------------
# Exploration intents (non-initiative mode)
# ---------------------------------------------------------------------------

ExplorationIntentType = Literal["move", "talk", "interact", "scout", "choose", "retreat", "wait"]


class MoveIntent(TypedDict):
    type: Literal["move"]
    actor_id: str
    to: Pos  # destination; the engine pathfinds with walls and closed doors


class TalkIntent(TypedDict):
    type: Literal["talk"]
    actor_id: str
    target_id: str  # cast id; the actor must see the target and be in its room
    text: str  # free text, capped at TALK_TEXT_MAX; the DM layer maps it, the engine records it


class InteractIntent(TypedDict):
    type: Literal["interact"]
    actor_id: str
    object: "ObjectIntent"


ScoutTowardKind = Literal["exit", "room"]
"""What `ScoutIntent.toward` names. `exit` is an exit id; `room` is a room id."""


class ScoutIntent(TypedDict):
    type: Literal["scout"]
    actor_id: str
    toward: str  # exit id or room id; toward_kind disambiguates when it is both
    toward_kind: NotRequired[ScoutTowardKind]  # optional; absent infers iff the id is exactly one kind


class ChooseIntent(TypedDict):
    type: Literal["choose"]
    actor_id: str
    choice_id: str
    option_id: str


class RetreatIntent(TypedDict):
    type: Literal["retreat"]
    actor_id: str
    exit_id: str


class WaitIntent(TypedDict):
    type: Literal["wait"]
    actor_id: str


TALK_TEXT_MAX = 500
EXPLORATION_MOVE_FT = 30  # each exploration turn, a token may move up to its speed (30 ft default)


# ---------------------------------------------------------------------------
# Interactive objects
# ---------------------------------------------------------------------------

ObjectKind = Literal["door", "lever", "container", "trap", "mechanism", "special"]
"""v1 resolves door, lever and container. trap, mechanism and special are reserved."""


class ObjectIntent(TypedDict):
    actor_id: str
    object_id: str
    action: str  # e.g. "open", "close", "unlock", "pick", "bash", "pull", "take"
    tool: NotRequired[str | None]  # item id (key, thieves' tools) when the action needs one


class DiceRoll(TypedDict):
    kind: Literal["check", "attack", "damage"]
    skill: NotRequired[str | None]  # "athletics", "sleight_of_hand", ... or an ability "str"
    dc: NotRequired[int | None]
    rolls: list[int]
    modifier: int
    total: int
    success: NotRequired[bool | None]


class LinkedEffect(TypedDict):
    object_id: str
    state_before: str
    state_after: str


class ItemTransfer(TypedDict):
    item_id: str
    from_id: str  # object id
    to_id: str  # actor id


class ObjectResult(TypedDict):
    """What the engine resolved. Narration can only describe this, never change it."""

    event_id: int
    actor_id: str
    object_id: str
    action: str
    success: bool
    state_before: str
    state_after: str
    rolls: list[DiceRoll]
    costs: dict[str, int]  # e.g. {"action": 1, "movement_ft": 0}
    damage: int  # damage dealt to the object (bash), 0 otherwise
    object_hp: NotRequired[int | None]
    linked_effects: list[LinkedEffect]
    secrets_revealed: list[str]  # secret ids that fired for the first time; one-time, never again
    items_transferred: list[ItemTransfer]
    noise: bool  # True when the action may alert nearby creatures (bash)
    sight_changed: bool  # True when the visibility service recomputed because of it
    move_changed: bool


ObjectRejectionReason = Literal[
    "unknown_object",
    "not_visible",
    "out_of_reach",
    "bad_action",
    "wrong_state",
    "locked",
    "missing_tool",
    "no_uses_left",
    "insufficient_actions",
    "barred",
    "not_your_turn",
    "in_combat",
]


class ObjectRejection(TypedDict):
    """The engine refused the intent. State didn't change. The narrator phrases the reason."""

    event_id: int
    actor_id: str
    object_id: str
    action: str
    reason: ObjectRejectionReason
    detail: str  # short, player-safe; never names a hidden object or secret


# ---------------------------------------------------------------------------
# Visibility (fog of war)
# ---------------------------------------------------------------------------

TokenDetail = Literal["full", "marker"]
"""`full`: the client may show name, HP band, conditions. `marker`: position only
(reserved for partial cover; v1 always sends `full` for tokens in view)."""


HpBand = Literal["unhurt", "hurt", "bloodied", "down"]


class TokenView(TypedDict):
    """A creature token as a player may see it. Enemy and neutral tokens carry `hp_band`
    only, never numbers. Only `side == "party"` tokens are `PartyTokenView` with numeric HP."""

    id: str
    pos: Pos
    detail: TokenDetail
    side: Literal["party", "enemy", "neutral"]
    name: NotRequired[str]
    hp_band: HpBand
    conditions: NotRequired[list[str]]


class PartyTokenView(TokenView):
    """A party member's token: adds exact HP. Never used for enemy or neutral tokens."""

    hp: int
    hp_max: int


TOKEN_NUMERIC_FIELDS = ("hp", "hp_max", "temp_hp", "ac")
"""Fields that may appear on a token only when `side == "party"`."""


def hp_band(hp: int, hp_max: int) -> str:
    """unhurt (full), hurt, bloodied (at or below half), down (0)."""
    if hp <= 0:
        return "down"
    if hp_max > 0 and hp * 2 <= hp_max:
        return "bloodied"
    if hp < hp_max:
        return "hurt"
    return "unhurt"


class ObjectView(TypedDict):
    """An object as a player sees it: no story payload, no hidden links, no contents."""

    id: str
    kind: ObjectKind
    pos: Pos
    state: str
    name: str
    actions: list[str]  # actions the viewer could attempt now (validation still decides)


class SightQuery(TypedDict):
    """Engine -> visibility service."""

    viewer_id: str
    pos: Pos
    sight_range_ft: int  # v1: module setting, default 120
    conditions: list[str]  # "blinded" sees nothing in v1


class VisibilityDelta(TypedDict):
    """Visibility service -> one viewer's client, after a committed engine event.

    Ordering (deterministic, so deltas diff and replay byte-for-byte): tile lists
    (`newly_visible`, `newly_remembered`, `tiles_changed`) are in row-major order, by y
    and then x; token lists and object lists are sorted by id; `tokens_disappeared` is
    sorted by id. A viewer whose view didn't change gets no delta at all, never an empty one.
    """

    viewer_id: str
    event_id: int  # the engine event that caused it
    turn: int
    newly_visible: list[Tile]
    newly_remembered: list[str]  # tile ids that left view (their layout stays known)
    tiles_changed: list[Tile]  # already-known tiles whose blocks_sight/blocks_move/terrain changed (a door opened)
    tokens_appeared: list[TokenView | PartyTokenView]
    tokens_moved: list[TokenView | PartyTokenView]
    tokens_disappeared: list[str]
    objects_appeared: list[ObjectView]
    objects_changed: list[ObjectView]


class MapSnapshot(TypedDict):
    """Full per-viewer state, on join or reconnect."""

    viewer_id: str
    event_id: int  # last engine event already applied
    turn: int
    bounds: dict[str, int]  # {min_x, min_y, max_x, max_y}, feet; the outline is not a secret
    tiles: list[Tile]  # every tile that isn't hidden
    visibility: dict[str, TileVisibility]  # tile id -> state, for every tile that isn't hidden
    tokens: list[TokenView | PartyTokenView]  # only tokens currently visible
    objects: list[ObjectView]  # only objects that have been seen and aren't hidden


class PlayerView(TypedDict):
    """Everything one player's client may receive. Leak tests run on this, serialized."""

    viewer_id: str
    event_id: int
    mode: Mode
    map: MapSnapshot
    party: list[PartyMember]
    room_id: str | None
    known_secrets: list[str]  # secret ids revealed to this viewer (ids only; text comes via narration)
    open_choice: ChoicePromptPayload | None
    hooks: list[Hook]  # recent hooks with scope party, or viewer scope naming this viewer
    active_actor_id: NotRequired[str | None]  # whose exploration turn it is (or the combat actor)


class TableView(TypedDict):
    """Stream or table view: the union of what the party sees now. Still player-safe."""

    event_id: int
    mode: Mode
    map: MapSnapshot  # viewer_id == "table"
    party: list[PartyMember]


class DMView(TypedDict):
    """Everything. For the DM layer and admins only. Never serialized to a player."""

    event_id: int
    mode: Mode
    module_id: str
    state: dict[str, Any]  # full exploration state, including combat state while in combat
    per_viewer: dict[str, MapSnapshot]


# ---------------------------------------------------------------------------
# Arc and event snapshots (DM-layer story state, engine-recorded)
# ---------------------------------------------------------------------------


class ArcSnapshot(TypedDict):
    """PROVISIONAL until the DM swarm's fields land (via CTO, by 4 PM ET on Nov 29)."""

    arc_id: str
    stage_id: str
    stages_seen: list[str]
    flags: dict[str, bool | int | str]
    secrets_revealed: list[str]
    choices_made: dict[str, str]  # choice id -> option id
    resolution_id: str | None


class EventSnapshot(TypedDict):
    """What the DM layer reads after each engine step."""

    event: EngineEvent
    hooks: list[Hook]
    deltas: dict[str, VisibilityDelta]  # viewer id -> delta
    party_status: PartyStatusPayload
    arc: ArcSnapshot | None


# ---------------------------------------------------------------------------
# Narration (PROVISIONAL: the DM swarm drafts it by 4 PM ET, CTO fixes it at I1)
# ---------------------------------------------------------------------------

NarratorMode = Literal["off", "offline", "broker", "llm"]
"""Matches the shipping `--narrator` modes: `offline` is the template narrator, `broker` is
the LLM (Gemini) through the gateway's model broker, and `llm` is the local AI DM table's own
model narrator. Game state is identical in all of them."""
NARRATION_TEXT_MAX = 1200


class NarrationRequest(TypedDict):
    """Engine/DM layer -> narrator. `facts` holds only what the audience may know."""

    request_id: str
    event_id: int
    hook: str  # one of HOOK_TYPES, or "combat_outcome" (narration-only, from one events_for_viewer record)
    audience: HookScope
    viewer_ids: list[str]
    facts: dict[str, Any]  # player-safe: built from PlayerView data and revealed secrets only
    style: NotRequired[str]  # e.g. "dm_voice"
    max_chars: int


class NarrationLine(TypedDict):
    """Narrator -> clients. Narration never changes state."""

    request_id: str
    event_id: int
    text: str  # plain text, <= NARRATION_TEXT_MAX, no markup
    source: NarratorMode
    rev: int  # 0 for the first text; a client replaces a line's text only with a higher rev
    audience: HookScope
    viewer_ids: list[str]


def player_object_result(result: ObjectResult) -> PlayerObjectResult:
    """Project an engine `ObjectResult` to its player-safe form (see `PlayerObjectResult`)."""
    rolls: list[PlayerDiceRoll] = []
    for r in result.get("rolls") or []:
        pr: PlayerDiceRoll = {
            "kind": r["kind"],
            "rolls": list(r.get("rolls") or []),
            "modifier": int(r.get("modifier", 0)),
            "total": int(r.get("total", 0)),
        }
        if r.get("skill") is not None:
            pr["skill"] = r["skill"]
        if r.get("success") is not None:
            pr["success"] = bool(r["success"])
        rolls.append(pr)
    hp = result.get("object_hp")
    return {
        "event_id": int(result["event_id"]),
        "actor_id": result["actor_id"],
        "object_id": result["object_id"],
        "action": result["action"],
        "success": bool(result["success"]),
        "state_before": result["state_before"],
        "state_after": result["state_after"],
        "rolls": rolls,
        "damage": int(result.get("damage") or 0),
        "broke": hp is not None and int(hp) <= 0 and result["state_after"] != result["state_before"],
        "secrets_revealed": list(result.get("secrets_revealed") or []),
        "items_transferred": [dict(t) for t in result.get("items_transferred") or []],
        "noise": bool(result.get("noise")),
    }


# ---------------------------------------------------------------------------
# Pre-resolution gate (F1, F2). No dice. Callers keep the state they passed in.
# ---------------------------------------------------------------------------

BAD_ACTION_DETAIL = "You can't do that with it."
"""Player-safe detail for the existing `bad_action` object rejection."""

SCOUT_BAD_ACTION_DETAIL = "You can't look that way."
"""Same sentence for an ambiguous id (both an exit and a room, with no kind) and
for a present kind that does not match, so the answer doesn't reveal which."""

_ID_ECHO_MAX = 64


def _echo_id(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value[:_ID_ECHO_MAX]


def _bad_action(event_id: Any, actor_id: Any, object_id: Any, action: Any, detail: str) -> ObjectRejection:
    eid = int(event_id) if isinstance(event_id, int) and not isinstance(event_id, bool) else 0
    return {
        "event_id": eid,
        "actor_id": _echo_id(actor_id),
        "object_id": _echo_id(object_id),
        "action": _echo_id(action),
        "reason": "bad_action",
        "detail": detail,
    }


def _room_ids(module: Any) -> set[str]:
    if not isinstance(module, dict):
        return set()
    rooms = module.get("rooms")
    if not isinstance(rooms, list):
        return set()
    return {r["id"] for r in rooms if isinstance(r, dict) and isinstance(r.get("id"), str)}


def _exit_ids(module: Any) -> set[str]:
    if not isinstance(module, dict):
        return set()
    rooms = module.get("rooms")
    if not isinstance(rooms, list):
        return set()
    found: set[str] = set()
    for room in rooms:
        if not isinstance(room, dict):
            continue
        exits = room.get("exits")
        if not isinstance(exits, list):
            continue
        for ex in exits:
            if isinstance(ex, dict) and isinstance(ex.get("id"), str):
                found.add(ex["id"])
    return found


def screen_exploration_intent(
    state: Any,
    intent: Any,
    rng: Any = None,
    *,
    module: Any = None,
    event_id: int = 0,
) -> ObjectRejection | None:
    """Gate one exploration intent before resolution. Never draws from `rng`.

    Returns the existing `bad_action` rejection, and does not write to `state`, when:

    - an `interact` intent's `actor_id` differs from its inner `object.actor_id`
      (a missing inner `actor_id` is not this rejection);
    - a `scout` whose `toward_kind`, when present, does not match the id, or whose
      `toward_kind` is absent and the id is both an exit and a room (ambiguous).
      An absent kind with an id that is exactly one of those is inferred. An id
      that is neither is not this rejection.

    Any other intent, including a well-formed interact or scout, returns None.
    Garbage never raises: it is either a rejection or None.
    """
    del state, rng  # accepted so the caller can pass the session; neither is read or advanced
    if not isinstance(intent, dict):
        return None
    kind = intent.get("type")
    if kind == "interact":
        outer = intent.get("actor_id")
        oi = intent.get("object")
        if not isinstance(oi, dict) or "actor_id" not in oi:
            return None
        if oi.get("actor_id") == outer:
            return None
        return _bad_action(event_id, outer, oi.get("object_id"), oi.get("action"), BAD_ACTION_DETAIL)
    if kind == "scout":
        toward = intent.get("toward")
        is_exit = isinstance(toward, str) and toward in _exit_ids(module)
        is_room = isinstance(toward, str) and toward in _room_ids(module)
        # Omitted or JSON null: infer when the id is exactly one kind.
        # bad_action only when that id is both (ambiguous), or a present kind does not match.
        if "toward_kind" not in intent or intent.get("toward_kind") is None:
            if is_exit and is_room:
                return _bad_action(event_id, intent.get("actor_id"), toward, "scout", SCOUT_BAD_ACTION_DETAIL)
            return None
        specified = intent.get("toward_kind")
        if (specified == "exit" and is_exit) or (specified == "room" and is_room):
            return None
        return _bad_action(event_id, intent.get("actor_id"), toward, "scout", SCOUT_BAD_ACTION_DETAIL)
    return None


__all__ = [name for name in dir() if not name.startswith("_")]
