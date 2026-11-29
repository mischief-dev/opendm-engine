"""Pluggable AI Dungeon Master / Narrator layer for SRD 2024 Arena & Tabletop.

Neuro-symbolic invariants:
- Pure read-only sidecar over already-adjudicated engine outputs.
- Zero mechanical authority: never imports compiler/rules_compiler, never
  mutates EncounterState, RNG, legal actions, events, scorecard, or digests.
- Strict partial observability: never receives or emits hidden enemy HP, AC,
  save DCs, remaining spell slots, or death-save rolls/tallies.
- Secret-scrubbed everywhere via `scrub_secrets()`.
- Python 3.11+ standard library only.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
from typing import Any, Protocol

from .agents import (
    AnthropicDriver,
    BaseLLMDriver,
    HttpTransport,
    OpenAICompatDriver,
    ProviderUnavailable,
    _assert_safe_llm_url,
    _reject_control_chars_in_secret,
    create_driver,
    scrub_secrets,
)
from .jev import JevDriver
from .runner import _observer_event_text

# ---------------------------------------------------------------------------
# Public Constants & Canonical Entry Schema
# ---------------------------------------------------------------------------

DM_STYLES: tuple[str, ...] = ("classic", "terse", "cinematic")
NARRATION_KINDS: tuple[str, ...] = ("scene", "action", "rest", "finish")
NARRATION_SOURCES: tuple[str, ...] = ("llm", "offline")

DEFAULT_NARRATOR_TIMEOUT_S: float = 8.0
DEFAULT_NARRATOR_MAX_TOKENS: int = 220
DEFAULT_NARRATOR_TEMPERATURE: float = 0.7
MAX_NARRATION_CHARS: int = 600

_RECENT_BEATS_MAX: int = 4

_ROUTINE_END_TURN_EVENTS: frozenset[str] = frozenset(
    {"turn_ended", "turn_started", "effect_expired"}
)

_HIDDEN_COMBATANT_FIELDS: frozenset[str] = frozenset(
    {
        "hp",
        "hp_max",
        "temp_hp",
        "ac",
        "effective_ac",
        "spellcasting",
        "slots",
        "slots_max",
        "feat_spellcasting",
        "death_saves",
        "class_resources",
        "ability_mods",
        "saves",
    }
)

_HIDDEN_EVENT_STAT_FIELDS: frozenset[str] = frozenset(
    {
        "target_ac",
        "ac",
        "ac_before",
        "ac_after",
        "hp",
        "hp_max",
        "hp_before",
        "hp_after",
        "remaining_hp",
        "temp_hp",
        "temp_hp_after",
        "slots",
        "slots_max",
    }
)

_DEATH_SAVE_PRIVATE_FIELDS: frozenset[str] = frozenset(
    {
        "roll",
        "rolls",
        "chosen",
        "successes",
        "failures",
        "failures_total",
        "failures_added",
    }
)

_EXTRA_LEAK_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:AC|DC)\s*[:=]\s*\d+\b", re.IGNORECASE),
    re.compile(r"\bHP\s*[:=]\s*\d+(?:\s*/\s*\d+)?\b", re.IGNORECASE),
    re.compile(r"\s*:\s*\d+\s*/\s*3\s+(?:successes?|failures?)\b", re.IGNORECASE),
    re.compile(r"\b\d+\s*/\s*3\s+(?:successes?|failures?)\b", re.IGNORECASE),
    re.compile(r"\(\s*\)"),
)

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_LEADING_DM_PREFIX_RE = re.compile(r"^\s*(?:\[DM\]|DM:)\s*", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*\s*(.*?)```", re.DOTALL)


# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------


class Narrator(Protocol):
    style: str
    source: str
    last_source: str

    def narrate_scene(self, context: dict[str, Any]) -> str: ...

    def narrate_action(
        self, action_record: dict[str, Any], context: dict[str, Any]
    ) -> str | None: ...

    def narrate_short_rest(
        self, rest_record: dict[str, Any], context: dict[str, Any]
    ) -> str: ...

    def narrate_finish(
        self, result: dict[str, Any], context: dict[str, Any]
    ) -> str: ...


# ---------------------------------------------------------------------------
# Sanitization & Entry Helpers
# ---------------------------------------------------------------------------


def _validate_style(style: Any) -> str:
    if not isinstance(style, str):
        raise ValueError(
            f"Invalid dm_style {style!r}. Expected one of: {', '.join(DM_STYLES)}."
        )
    norm = style.strip().lower()
    if norm not in DM_STYLES:
        raise ValueError(
            f"Invalid dm_style {style!r}. Expected one of: {', '.join(DM_STYLES)}."
        )
    return norm


def _truncate_clean(text: str, limit: int = MAX_NARRATION_CHARS) -> str:
    if len(text) <= limit:
        return text
    cutoff = max(1, limit - 1)
    head = text[:cutoff]
    if " " in head:
        head = head.rsplit(" ", 1)[0]
    head = head.rstrip(" ,;:-")
    if not head:
        head = text[:cutoff].rstrip()
    return head + "\u2026"


def sanitize_narration_text(
    text: str, *, secrets: list[str] | None = None
) -> str:
    """Scrub secrets, strip hidden mechanical leaks, normalize whitespace, and bound length."""
    if text is None:
        return ""
    cleaned = scrub_secrets(str(text), secrets)
    cleaned = _observer_event_text(cleaned)
    for pattern in _EXTRA_LEAK_RES:
        cleaned = pattern.sub("", cleaned)
    cleaned = _CTRL_RE.sub(" ", cleaned)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    cleaned = re.sub(r"\s+([.,;!?])", r"\1", cleaned)
    return _truncate_clean(cleaned, MAX_NARRATION_CHARS)


def sanitize_narration_context(context: dict[str, Any]) -> dict[str, Any]:
    """Deep-copy context and strip hidden mechanical stats from the opposing side."""
    if not isinstance(context, dict):
        return {}
    out = copy.deepcopy(context)
    viewer_side = str(out.get("viewer_side") or "party").strip().lower()
    if viewer_side not in ("party", "enemy"):
        viewer_side = "party"
    out["viewer_side"] = viewer_side

    hidden_key = "party" if viewer_side == "enemy" else "enemies"
    hidden_list = out.get(hidden_key)
    if isinstance(hidden_list, list):
        sanitized_roster: list[Any] = []
        for entry in hidden_list:
            if isinstance(entry, dict):
                clean_entry = {
                    k: v
                    for k, v in entry.items()
                    if k not in _HIDDEN_COMBATANT_FIELDS
                }
                sanitized_roster.append(clean_entry)
            else:
                sanitized_roster.append(entry)
        out[hidden_key] = sanitized_roster

    for str_key in ("scenario_name", "description", "dungeon_name", "room_name", "next_room_name"):
        if isinstance(out.get(str_key), str):
            out[str_key] = sanitize_narration_text(out[str_key])

    return out


def _is_opposing_side(
    combatant_id: str | None,
    viewer_side: str,
    combatant_sides: dict[str, str],
) -> bool:
    if not combatant_id:
        return False
    side = combatant_sides.get(str(combatant_id))
    if not side:
        return False
    return str(side).strip().lower() != viewer_side


def sanitize_action_for_narration(
    action_record: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Return a partial-observability-safe, secret-scrubbed copy of an action record."""
    if not isinstance(action_record, dict):
        return {}
    ctx = context if isinstance(context, dict) else {}
    viewer_side = str(ctx.get("viewer_side") or "party").strip().lower()
    if viewer_side not in ("party", "enemy"):
        viewer_side = "party"
    raw_sides = ctx.get("combatant_sides")
    combatant_sides: dict[str, str] = (
        {str(k): str(v) for k, v in raw_sides.items()}
        if isinstance(raw_sides, dict)
        else {}
    )

    out: dict[str, Any] = {}
    for key in (
        "seq",
        "round",
        "actor_id",
        "actor_name",
        "side",
        "intent",
        "auto_skipped",
        "auto_end_turn",
        "forced_fallback",
    ):
        if key in action_record:
            out[key] = copy.deepcopy(action_record[key])

    actor_side = str(action_record.get("side") or "").strip().lower()
    if not actor_side and action_record.get("actor_id"):
        actor_side = str(
            combatant_sides.get(str(action_record["actor_id"]), "")
        ).strip().lower()

    # Scrub or omit table_talk (never expose hidden opposing side's table talk).
    raw_talk = action_record.get("table_talk")
    if isinstance(raw_talk, str) and raw_talk.strip():
        if actor_side and actor_side != viewer_side:
            out["table_talk"] = None
        else:
            out["table_talk"] = sanitize_narration_text(raw_talk)
    else:
        out["table_talk"] = None

    # Sanitize narrative_hooks.
    raw_hooks = action_record.get("narrative_hooks")
    if isinstance(raw_hooks, list):
        out["narrative_hooks"] = [
            sanitize_narration_text(str(h))
            for h in raw_hooks
            if isinstance(h, str) and h.strip()
        ]
    else:
        out["narrative_hooks"] = []

    # Sanitize structured events.
    raw_events = action_record.get("events")
    clean_events: list[dict[str, Any]] = []
    if isinstance(raw_events, list):
        for ev in raw_events:
            if not isinstance(ev, dict):
                continue
            ev_copy = copy.deepcopy(ev)
            ev_type = str(ev_copy.get("type") or "")

            for stat_key in _HIDDEN_EVENT_STAT_FIELDS:
                ev_copy.pop(stat_key, None)

            if ev_type in ("death_save", "death_save_damage_failure"):
                for ds_key in _DEATH_SAVE_PRIVATE_FIELDS:
                    ev_copy.pop(ds_key, None)

            # Strip save DC when sourced from the opposing side (or unknown source on hidden action).
            source_id = ev_copy.get("source_id") or ev_copy.get("actor_id") or action_record.get("actor_id")
            source_is_hidden = _is_opposing_side(
                str(source_id) if source_id else None, viewer_side, combatant_sides
            ) or (bool(actor_side) and actor_side != viewer_side)
            if source_is_hidden or ev_type in ("saving_throw", "monster_save_action"):
                if source_is_hidden or _is_opposing_side(
                    str(ev_copy.get("actor_id") or ""), viewer_side, combatant_sides
                ):
                    ev_copy.pop("dc", None)
                    ev_copy.pop("save_dc", None)
                elif ev_type == "saving_throw" and not ev_copy.get("source_id"):
                    # If we cannot verify the save DC belongs to viewer_side, omit it.
                    target_id = str(ev_copy.get("target_id") or "")
                    if target_id and not _is_opposing_side(target_id, viewer_side, combatant_sides):
                        ev_copy.pop("dc", None)

            clean_events.append(ev_copy)
    out["events"] = clean_events
    return out


def sanitize_short_rest_for_narration(
    rest_record: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Return a partial-observability-safe copy of a short-rest record.

    When viewer_side is 'enemy' (including --as dm), strip opposing-side per-PC
    HP, hit dice, spell slot, and class resource details completely.
    """
    if not isinstance(rest_record, dict):
        return {"taken": False, "per_pc": {}}
    ctx = context if isinstance(context, dict) else {}
    viewer_side = str(ctx.get("viewer_side") or "party").strip().lower()
    if viewer_side not in ("party", "enemy"):
        viewer_side = "party"

    out: dict[str, Any] = {
        "taken": bool(rest_record.get("taken", False)),
    }
    for meta_key in ("after_room_index", "after_room_id"):
        if meta_key in rest_record:
            out[meta_key] = copy.deepcopy(rest_record[meta_key])
    if viewer_side == "enemy":
        out["per_pc"] = {}
    else:
        per_pc = rest_record.get("per_pc")
        out["per_pc"] = copy.deepcopy(per_pc) if isinstance(per_pc, dict) else {}
    return out


def make_narration_entry(
    seq: int,
    kind: str,
    text: str,
    *,
    source: str,
    round: int | None = None,
    room_index: int | None = None,
) -> dict[str, Any]:
    """Validate and construct a canonical narration entry dict."""
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        raise ValueError(f"Narration entry 'seq' must be an int >= 1, got {seq!r}.")
    if kind not in NARRATION_KINDS:
        raise ValueError(
            f"Invalid narration kind {kind!r}. Expected one of: {', '.join(NARRATION_KINDS)}."
        )
    if source not in NARRATION_SOURCES:
        raise ValueError(
            f"Invalid narration source {source!r}. Expected one of: {', '.join(NARRATION_SOURCES)}."
        )
    if round is not None and (not isinstance(round, int) or isinstance(round, bool) or round < 1):
        raise ValueError(f"Narration entry 'round' must be int >= 1 or None, got {round!r}.")
    if room_index is not None and (
        not isinstance(room_index, int) or isinstance(room_index, bool) or room_index < 0
    ):
        raise ValueError(
            f"Narration entry 'room_index' must be int >= 0 or None, got {room_index!r}."
        )
    return {
        "seq": seq,
        "kind": kind,
        "round": round,
        "room_index": room_index,
        "text": sanitize_narration_text(text),
        "source": source,
    }


# ---------------------------------------------------------------------------
# Shared Skip Policy & Formatting Helpers
# ---------------------------------------------------------------------------


def _should_skip_action(action_record: dict[str, Any], style: str) -> bool:
    """Return True if this action record is boilerplate that should not be narrated."""
    events = action_record.get("events")
    hooks = action_record.get("narrative_hooks")
    ev_list = events if isinstance(events, list) else []
    hook_list = [h for h in (hooks if isinstance(hooks, list) else []) if isinstance(h, str) and h.strip()]

    if not ev_list and not hook_list:
        return True

    intent = action_record.get("intent")
    intent_type = str(intent.get("type") or "").strip().lower() if isinstance(intent, dict) else ""
    ev_types = [str(e.get("type") or "") for e in ev_list if isinstance(e, dict)]

    if intent_type == "end_turn" and ev_types and all(t in _ROUTINE_END_TURN_EVENTS for t in ev_types):
        return True

    if style == "terse" and intent_type == "move" and ev_types and all(t == "moved" for t in ev_types):
        return True

    return False


def _det_pick(options: tuple[str, ...], *parts: Any) -> str:
    """Deterministically choose a phrasing template without using Python's RNG or hash seed."""
    key = "|".join(str(p) for p in parts)
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    idx = int.from_bytes(digest[:4], "big") % len(options)
    return options[idx]


def _humanize_slug(slug: str | None) -> str:
    if not slug:
        return ""
    raw = str(slug).strip()
    if ":" in raw:
        raw = raw.split(":", 1)[1]
    return raw.replace("-", " ").replace("_", " ").strip().title()


def _join_names(names: list[str]) -> str:
    clean = [n for n in names if n]
    if not clean:
        return ""
    if len(clean) == 1:
        return clean[0]
    if len(clean) == 2:
        return f"{clean[0]} and {clean[1]}"
    return ", ".join(clean[:-1]) + f", and {clean[-1]}"


def _resolve_name(
    cid: str | None,
    names: dict[str, str],
    fallback: str = "someone",
) -> str:
    if not cid:
        return fallback
    return names.get(str(cid)) or _humanize_slug(str(cid)) or fallback


def _describe_terrain(
    bounds: dict[str, Any] | None, terrain: dict[str, Any] | None
) -> str:
    parts: list[str] = []
    if isinstance(bounds, dict):
        try:
            width = int(bounds["max_x"]) - int(bounds["min_x"]) + 5
            height = int(bounds["max_y"]) - int(bounds["min_y"]) + 5
            if width > 0 and height > 0:
                parts.append(f"a {width}-by-{height}-foot chamber")
        except (KeyError, TypeError, ValueError):
            pass

    if isinstance(terrain, dict):
        walls = terrain.get("walls")
        if isinstance(walls, list) and walls:
            parts.append("stone walls carving tight sightlines")
        difficult = terrain.get("difficult_terrain")
        if isinstance(difficult, list) and difficult:
            parts.append("treacherous rubble underfoot")
        cover = terrain.get("cover")
        if isinstance(cover, list) and cover:
            kinds = {
                str(c.get("kind") or "").lower()
                for c in cover
                if isinstance(c, dict)
            }
            if "three_quarters" in kinds and "half" in kinds:
                parts.append("pillars and low barricades offering half and three-quarters cover")
            elif "three_quarters" in kinds:
                parts.append("heavy pillars offering three-quarters cover")
            else:
                parts.append("scattered cover across the floor")

    return _join_names(parts)


# ---------------------------------------------------------------------------
# OfflineNarrator
# ---------------------------------------------------------------------------


class OfflineNarrator:
    """Deterministic, zero-network tabletop DM narrator with three prose presets."""

    def __init__(self, style: str = "classic") -> None:
        self.style: str = _validate_style(style)
        self.source: str = "offline"
        self.last_source: str = "offline"
        self.name: str = f"offline:{self.style}"

    def narrate_scene(self, context: dict[str, Any]) -> str:
        self.last_source = "offline"
        ctx = sanitize_narration_context(context)
        title = (
            ctx.get("room_name")
            or ctx.get("scenario_name")
            or ctx.get("dungeon_name")
            or "The Battlefield"
        )
        dungeon_name = ctx.get("dungeon_name")
        room_idx = ctx.get("room_index")
        total_rooms = ctx.get("total_rooms")
        room_tag = ""
        if isinstance(room_idx, int) and isinstance(total_rooms, int) and total_rooms > 0:
            room_tag = f"Room {room_idx + 1} of {total_rooms}"

        party_list = ctx.get("party") if isinstance(ctx.get("party"), list) else []
        enemy_list = ctx.get("enemies") if isinstance(ctx.get("enemies"), list) else []
        party_names = [
            str(p.get("name") or p.get("id"))
            for p in party_list
            if isinstance(p, dict) and p.get("alive", True)
        ]
        enemy_names = [
            str(e.get("name") or e.get("id"))
            for e in enemy_list
            if isinstance(e, dict) and e.get("alive", True)
        ]

        terrain_desc = _describe_terrain(ctx.get("bounds"), ctx.get("terrain"))
        party_str = _join_names(party_names) or "the party"
        enemy_str = _join_names(enemy_names) or "hostile silhouettes"
        enemy_count = len(enemy_names)

        init_order = ctx.get("initiative_order")
        first_up = (
            str(init_order[0])
            if isinstance(init_order, list) and init_order
            else ""
        )

        if self.style == "terse":
            prefix = f"{room_tag}: {title}" if room_tag else str(title)
            terrain_bit = f" ({terrain_desc})" if terrain_desc else ""
            lead_bit = f" {first_up} acts first." if first_up else ""
            text = f"{prefix}{terrain_bit} — {party_str} vs. {enemy_str}.{lead_bit}"
            return sanitize_narration_text(text)

        if self.style == "cinematic":
            loc_prefix = (
                f"Deep within {dungeon_name}, the threshold opens onto {title}"
                if dungeon_name and title != dungeon_name
                else f"Tension snaps tight across {title}"
            )
            if room_tag:
                loc_prefix = f"{room_tag} — {loc_prefix}"
            terrain_clause = (
                f", {terrain_desc}."
                if terrain_desc
                else "."
            )
            foe_noun = "a lone adversary" if enemy_count == 1 else f"{enemy_count} foes"
            threat_clause = (
                f" Ahead, {foe_noun} — {enemy_str} — surge forward to meet {party_str}."
                if enemy_count
                else f" {party_str} fan out, weapons drawn."
            )
            lead_clause = (
                f" Steel clears leather as {first_up} seizes the opening heartbeat."
                if first_up
                else " Initiative is drawn; battle begins."
            )
            return sanitize_narration_text(loc_prefix + terrain_clause + threat_clause + lead_clause)

        # classic style
        header = f"{room_tag} — {title}" if room_tag else str(title)
        terrain_clause = f" opens into {terrain_desc}." if terrain_desc else " lies before the party."
        clash_clause = (
            f" {party_str} square off against {enemy_str}."
            if enemy_names
            else f" {party_str} ready their arms."
        )
        lead_clause = f" {first_up} takes the initiative." if first_up else ""
        return sanitize_narration_text(header + terrain_clause + clash_clause + lead_clause)

    def narrate_action(
        self, action_record: dict[str, Any], context: dict[str, Any]
    ) -> str | None:
        self.last_source = "offline"
        clean_ctx = sanitize_narration_context(context)
        clean_act = sanitize_action_for_narration(action_record, clean_ctx)

        if _should_skip_action(clean_act, self.style):
            return None

        names_raw = clean_ctx.get("combatant_names")
        names: dict[str, str] = (
            {str(k): str(v) for k, v in names_raw.items()}
            if isinstance(names_raw, dict)
            else {}
        )
        actor_id = str(clean_act.get("actor_id") or "")
        actor_name = str(
            clean_act.get("actor_name")
            or names.get(actor_id)
            or _humanize_slug(actor_id)
            or "A combatant"
        )
        seq = clean_act.get("seq", 0)
        rnd = clean_act.get("round", clean_ctx.get("round", 1))
        events = clean_act.get("events") if isinstance(clean_act.get("events"), list) else []
        hooks = clean_act.get("narrative_hooks") if isinstance(clean_act.get("narrative_hooks"), list) else []
        seed_parts = (seq, rnd, actor_name, len(events))

        sentences: list[str] = []

        # Collect key event groups for coherent narration.
        attacks = [e for e in events if e.get("type") in ("attack_roll", "spell_attack_roll")]
        damages = [e for e in events if e.get("type") == "damage_applied"]
        masteries = [e for e in events if e.get("type") == "mastery_triggered"]
        sneak_attacks = [e for e in events if e.get("type") == "sneak_attack_triggered"]
        spells = [e for e in events if e.get("type") in ("spell_cast", "spell_cast_narrative")]
        heals = [e for e in events if e.get("type") == "healing_applied"]
        temp_hps = [e for e in events if e.get("type") == "temp_hp_applied"]
        saves = [e for e in events if e.get("type") == "saving_throw"]
        monster_saves = [e for e in events if e.get("type") == "monster_save_action"]
        conds_applied = [e for e in events if e.get("type") == "condition_applied"]
        conds_ended = [e for e in events if e.get("type") == "condition_ended"]
        concs_started = [e for e in events if e.get("type") == "concentration_started"]
        concs_ended = [e for e in events if e.get("type") == "concentration_ended"]
        spell_blocked = [e for e in events if e.get("type") == "spell_blocked"]
        leg_res = [e for e in events if e.get("type") == "legendary_resistance_used"]
        parries = [e for e in events if e.get("type") == "reaction_parry"]
        oas = [e for e in events if e.get("type") == "opportunity_attack"]
        class_feats = [e for e in events if e.get("type") == "class_feature_used"]
        death_saves = [e for e in events if e.get("type") == "death_save"]
        stabilized = [e for e in events if e.get("type") == "pc_stabilized"]
        unconscious = [e for e in events if e.get("type") == "pc_unconscious"]
        defeated = [e for e in events if e.get("type") in ("combatant_defeated", "combatant_died")]
        death_bursts = [e for e in events if e.get("type") == "death_burst"]
        teleports = [e for e in events if e.get("type") == "teleported"]
        stood_ups = [e for e in events if e.get("type") == "stood_up"]
        moves = [e for e in events if e.get("type") == "moved"]
        insp = [e for e in events if e.get("type") == "heroic_inspiration_spent"]
        shields_gear = [e for e in events if e.get("type") in ("shield_donned", "shield_doffed")]

        # 1. Reactions: Opportunity Attack / Shield / Parry
        for oa in oas:
            oa_actor = _resolve_name(oa.get("actor_id"), names, "An enemy")
            oa_target = _resolve_name(oa.get("target_id"), names, actor_name)
            wep = _humanize_slug(oa.get("weapon") or oa.get("action")) or "a quick strike"
            if self.style == "terse":
                sentences.append(f"{oa_actor} takes an Opportunity Attack on {oa_target} ({wep}).")
            else:
                sentences.append(
                    f"Seizing the opening, {oa_actor} lashes out at {oa_target} with {wep} as an Opportunity Attack!"
                )

        # 2. Spells (non-reaction primary casts, plus reaction Shield)
        primary_spells = [s for s in spells if not s.get("reaction") and not s.get("as_reaction")]
        reaction_spells = [s for s in spells if s.get("reaction") or s.get("as_reaction")]

        for rs in reaction_spells:
            r_actor = _resolve_name(rs.get("actor_id"), names, "A defender")
            s_name = _humanize_slug(rs.get("spell")) or "a ward"
            if self.style == "terse":
                sentences.append(f"{r_actor} reacts with {s_name}.")
            elif self.style == "cinematic":
                sentences.append(
                    f"A shimmering barrier of {s_name} snaps into place around {r_actor} at the last split-second!"
                )
            else:
                sentences.append(f"{r_actor} throws up a reactive {s_name} to turn the blow aside.")

        for parry in parries:
            p_actor = _resolve_name(parry.get("actor_id"), names, "A defender")
            if self.style == "terse":
                sentences.append(f"{p_actor} parries.")
            else:
                sentences.append(f"{p_actor} flashes steel in a sharp parry to deflect the strike.")

        for sp in primary_spells:
            s_name = _humanize_slug(sp.get("spell")) or "a spell"
            t_ids = sp.get("target_ids") if isinstance(sp.get("target_ids"), list) else []
            t_names = [_resolve_name(tid, names) for tid in t_ids]
            target_str = _join_names(t_names)
            if not attacks and not heals and not teleports:
                if target_str:
                    if self.style == "terse":
                        sentences.append(f"{actor_name} casts {s_name} on {target_str}.")
                    elif self.style == "cinematic":
                        sentences.append(
                            f"Arcane power surges from {actor_name} as {s_name} erupts toward {target_str}!"
                        )
                    else:
                        sentences.append(f"{actor_name} invokes {s_name}, targeting {target_str}.")
                else:
                    sentences.append(f"{actor_name} casts {s_name}.")

        for blk in spell_blocked:
            b_target = _resolve_name(blk.get("target_id"), names, "the target")
            s_name = _humanize_slug(blk.get("spell")) or "the spell"
            sentences.append(f"{b_target}'s Shield deflects {s_name} harmlessly.")

        # 3. Monster save actions (breath weapons, glares, etc.)
        for msa in monster_saves:
            act_label = str(msa.get("action") or "a special ability")
            t_ids = msa.get("target_ids") if isinstance(msa.get("target_ids"), list) else []
            t_names = [_resolve_name(tid, names) for tid in t_ids]
            t_str = _join_names(t_names) or "the party"
            if self.style == "terse":
                sentences.append(f"{actor_name} unleashes {act_label} on {t_str}.")
            elif self.style == "cinematic":
                sentences.append(
                    f"{actor_name} unleashes {act_label} in a devastating wave across {t_str}!"
                )
            else:
                sentences.append(f"{actor_name} unleashes {act_label}, catching {t_str} in its path.")

        # 4. Weapon & spell attacks paired with damage
        if attacks:
            sentences.extend(
                self._narrate_attacks(
                    attacks, damages, sneak_attacks, names, seed_parts
                )
            )
        elif damages:
            # Save-based spell/ability/burst damage (no attack roll).
            sentences.extend(self._narrate_non_attack_damage(damages, actor_name, names))

        # 5. Weapon Masteries
        for m in masteries:
            m_name = str(m.get("mastery") or "").lower()
            m_target = _resolve_name(
                m.get("cleave_target_id") or m.get("target_id"), names, "the foe"
            )
            m_line = self._narrate_mastery(m_name, actor_name, m_target, m)
            if m_line:
                sentences.append(m_line)

        # 6. Legendary Resistance & Notable Saves (when not already covered by damage)
        for lr in leg_res:
            lr_target = _resolve_name(lr.get("target_id"), names, "The foe")
            sentences.append(f"{lr_target} burns a Legendary Resistance to shrug off the effect!")

        if saves and not damages and not attacks:
            failed = [_resolve_name(s.get("target_id"), names) for s in saves if not s.get("success")]
            passed = [_resolve_name(s.get("target_id"), names) for s in saves if s.get("success")]
            if failed and passed:
                sentences.append(
                    f"{_join_names(failed)} falter against the save while {_join_names(passed)} hold firm."
                )
            elif failed:
                sentences.append(f"{_join_names(failed)} fail to resist the effect.")
            elif passed:
                sentences.append(f"{_join_names(passed)} resist the effect cleanly.")

        # 7. Class Features & Healing / Temp HP
        for cf in class_feats:
            feat = str(cf.get("feature") or "").lower()
            if feat == "action_surge":
                if self.style == "terse":
                    sentences.append(f"{actor_name} triggers Action Surge.")
                elif self.style == "cinematic":
                    sentences.append(
                        f"{actor_name} digs deep and surges forward with a burst of relentless speed!"
                    )
                else:
                    sentences.append(f"{actor_name} calls on Action Surge to press the attack.")
            elif feat == "second_wind" and not heals:
                sentences.append(f"{actor_name} catches a Second Wind, steadying their breath.")
            elif feat == "lay_on_hands" and cf.get("mode") == "cure_poison":
                t_name = _resolve_name(cf.get("target_id"), names, "an ally")
                sentences.append(f"{actor_name} channels Lay on Hands to purge the poison from {t_name}.")
            elif feat == "preserve_life" and not heals:
                sentences.append(f"{actor_name} invokes Preserve Life to mend the wounded.")

        for heal in heals:
            amt = int(heal.get("amount") or 0)
            if amt <= 0:
                continue
            h_src = _resolve_name(heal.get("source_id"), names, actor_name)
            h_tgt = _resolve_name(heal.get("target_id"), names, actor_name)
            spell_or_feat = _humanize_slug(
                heal.get("spell") or heal.get("feature") or heal.get("trait")
            )
            revived = bool(heal.get("revived"))
            if heal.get("trait") == "regeneration":
                sentences.append(f"{h_tgt}'s wounds knit shut, regenerating {amt} HP.")
            elif revived:
                via = f" with {spell_or_feat}" if spell_or_feat else ""
                sentences.append(
                    f"{h_src} pulls {h_tgt} back from the brink{via}, restoring {amt} HP!"
                )
            elif h_src == h_tgt:
                via = f" via {spell_or_feat}" if spell_or_feat else ""
                sentences.append(f"{h_src} mends {amt} HP{via}.")
            else:
                via = f" with {spell_or_feat}" if spell_or_feat else ""
                sentences.append(f"{h_src} restores {amt} HP to {h_tgt}{via}.")

        for thp in temp_hps:
            t_tgt = _resolve_name(thp.get("target_id"), names, actor_name)
            s_name = _humanize_slug(thp.get("spell")) or "a protective ward"
            sentences.append(f"{t_tgt} is bolstered by {s_name}.")

        # 8. Concentration & Conditions
        for cs in concs_started:
            c_actor = _resolve_name(cs.get("actor_id"), names, actor_name)
            s_name = _humanize_slug(cs.get("spell")) or "the spell"
            if not primary_spells:
                sentences.append(f"{c_actor} locks concentration onto {s_name}.")

        for ce in concs_ended:
            c_actor = _resolve_name(ce.get("actor_id"), names, actor_name)
            s_name = _humanize_slug(ce.get("spell")) or "their spell"
            reason = str(ce.get("reason") or "").lower()
            if "damage" in reason or "broken" in reason or "failed" in reason:
                sentences.append(f"The blow shatters {c_actor}'s concentration on {s_name}!")
            else:
                sentences.append(f"{c_actor}'s concentration on {s_name} fades.")

        for ca in conds_applied:
            cond = _humanize_slug(ca.get("condition"))
            if not cond or cond.lower() == "unconscious":
                continue
            c_tgt = _resolve_name(ca.get("target_id"), names, "the target")
            sentences.append(f"{c_tgt} is left {cond}!")

        for cend in conds_ended:
            cond = _humanize_slug(cend.get("condition"))
            if not cond:
                continue
            c_tgt = _resolve_name(cend.get("target_id"), names, actor_name)
            sentences.append(f"{c_tgt} shakes off being {cond}.")

        # 9. Tactical actions (Dodge, Dash, Disengage, Help, Shield don/doff, Inspiration, Teleport, Stand, Move)
        for ev in events:
            et = str(ev.get("type") or "")
            if et == "action_dodge":
                sentences.append(
                    f"{actor_name} drops into a defensive stance, bracing to Dodge incoming blows."
                    if self.style != "terse"
                    else f"{actor_name} Dodges."
                )
            elif et == "action_dash":
                sentences.append(
                    f"{actor_name} breaks into a full sprint, covering ground rapidly."
                    if self.style != "terse"
                    else f"{actor_name} Dashes."
                )
            elif et == "action_disengage":
                sentences.append(
                    f"{actor_name} slips back with careful footwork, Disengaging cleanly."
                    if self.style != "terse"
                    else f"{actor_name} Disengages."
                )
            elif et == "action_help":
                h_ally = _resolve_name(ev.get("ally_id"), names, "an ally")
                h_tgt = _resolve_name(ev.get("target_id"), names, "the foe")
                sentences.append(f"{actor_name} creates an opening for {h_ally} against {h_tgt}.")

        for sg in shields_gear:
            if sg.get("type") == "shield_donned":
                sentences.append(f"{actor_name} straps on a shield.")
            else:
                sentences.append(f"{actor_name} stows their shield to fight two-handed.")

        for _ in insp:
            sentences.append(f"{actor_name} spends Heroic Inspiration to defy fate on the roll!")

        for tp in teleports:
            t_actor = _resolve_name(tp.get("actor_id"), names, actor_name)
            s_name = _humanize_slug(tp.get("spell")) or "a blink of magic"
            sentences.append(f"{t_actor} vanishes in a swirl of {s_name} and reappears across the field.")

        for su in stood_ups:
            s_actor = _resolve_name(su.get("actor_id"), names, actor_name)
            sentences.append(f"{s_actor} scrambles back to their feet.")

        if moves and not sentences:
            dist = sum(int(m.get("distance_ft") or 0) for m in moves)
            crawled = any(bool(m.get("crawled")) for m in moves)
            verb = "crawls" if crawled else _det_pick(
                ("advances", "shifts", "moves", "repositions"), *seed_parts
            )
            if self.style == "cinematic":
                sentences.append(
                    f"{actor_name} {verb} {dist} feet across the fray, seeking a sharper angle."
                    if dist > 0
                    else f"{actor_name} repositions across the battlefield."
                )
            else:
                sentences.append(
                    f"{actor_name} {verb} {dist} ft across the field."
                    if dist > 0
                    else f"{actor_name} shifts position."
                )

        # 10. Death Saves, Unconsciousness, Defeats, Death Bursts
        for ds in death_saves:
            d_actor = _resolve_name(ds.get("actor_id"), names, actor_name)
            outcome = str(ds.get("outcome") or "").lower()
            if outcome == "nat20_revive":
                sentences.append(f"{d_actor} gasps back to consciousness on a miraculous death save!")
            elif "fail" in outcome:
                sentences.append(f"{d_actor} falters on a grim death save, clinging to life.")
            else:
                sentences.append(f"{d_actor} steadies their breathing with a successful death save.")

        for st in stabilized:
            st_name = _resolve_name(st.get("combatant_id"), names, actor_name)
            sentences.append(f"{st_name} stabilizes on the floor.")

        for unc in unconscious:
            u_name = _resolve_name(unc.get("combatant_id"), names, "A hero")
            if self.style == "terse":
                sentences.append(f"{u_name} falls unconscious!")
            elif self.style == "cinematic":
                sentences.append(f"{u_name} crumples to the flagstones, darkness rushing in!")
            else:
                sentences.append(f"{u_name} drops unconscious!")

        for db in death_bursts:
            b_src = _resolve_name(db.get("source_id"), names, "The fallen creature")
            b_dmg = int(db.get("damage") or 0)
            b_type = _humanize_slug(db.get("damage_type")).lower() or "fiery"
            if b_dmg > 0:
                sentences.append(
                    f"In death, {b_src} erupts in a {b_type} blast ({b_dmg} {b_type} damage)!"
                )
            else:
                sentences.append(f"In death, {b_src} erupts in a violent burst!")

        seen_defeated: set[str] = set()
        for df in defeated:
            cid = str(df.get("combatant_id") or "")
            if cid in seen_defeated:
                continue
            seen_defeated.add(cid)
            d_name = _resolve_name(cid, names, "A combatant")
            if self.style == "terse":
                sentences.append(f"{d_name} goes down!")
            elif self.style == "cinematic":
                sentences.append(f"{d_name} crashes to the ground, vanquished!")
            else:
                sentences.append(f"{d_name} falls defeated!")

        # Fallback to sanitized engine hooks if no structured beat matched.
        if not sentences and hooks:
            sentences.append(" ".join(hooks[:2]))

        if not sentences:
            return None

        max_sentences = 3 if self.style == "cinematic" else 2
        combined = " ".join(sentences[:max_sentences])
        return sanitize_narration_text(combined) or None

    def _narrate_attacks(
        self,
        attacks: list[dict[str, Any]],
        damages: list[dict[str, Any]],
        sneak_attacks: list[dict[str, Any]],
        names: dict[str, str],
        seed_parts: tuple[Any, ...],
    ) -> list[str]:
        out: list[str] = []
        dmg_by_target: dict[str, list[dict[str, Any]]] = {}
        for d in damages:
            tid = str(d.get("target_id") or "")
            dmg_by_target.setdefault(tid, []).append(d)
        sneak_targets = {str(sa.get("target_id") or "") for sa in sneak_attacks}

        for idx, atk in enumerate(attacks):
            a_name = _resolve_name(atk.get("actor_id"), names, "The attacker")
            t_id = str(atk.get("target_id") or "")
            t_name = _resolve_name(t_id, names, "the target")
            wep = _humanize_slug(
                atk.get("weapon") or atk.get("action") or atk.get("spell")
            ) or "an attack"
            hit = bool(atk.get("hit"))
            crit = bool(atk.get("crit"))

            if not hit:
                if self.style == "terse":
                    out.append(f"{a_name} misses {t_name} ({wep}).")
                elif self.style == "cinematic":
                    verb = _det_pick(
                        ("whistles wide of", "glances harmlessly off", "fails to find purchase on"),
                        *seed_parts,
                        idx,
                    )
                    out.append(f"{a_name}'s {wep} {verb} {t_name}.")
                else:
                    out.append(f"{a_name} swings {wep} at {t_name}, but the strike goes wide.")
                continue

            # Pull next damage event for this target if present.
            dmg_list = dmg_by_target.get(t_id) or []
            dmg_ev = dmg_list.pop(0) if dmg_list else None
            total_dmg = int(dmg_ev.get("total_damage") or 0) if dmg_ev else 0
            dtype_str, mod_note = self._damage_detail(dmg_ev)
            sa_note = " with Sneak Attack" if t_id in sneak_targets else ""
            sneak_targets.discard(t_id)

            if crit:
                if self.style == "terse":
                    dmg_part = f" for {total_dmg} {dtype_str} damage" if total_dmg > 0 else ""
                    out.append(f"CRIT! {a_name} hammers {t_name} with {wep}{sa_note}{dmg_part}{mod_note}.")
                elif self.style == "cinematic":
                    dmg_part = f" tearing through for {total_dmg} {dtype_str} damage" if total_dmg > 0 else ""
                    out.append(
                        f"A devastating critical hit! {a_name} drives {wep}{sa_note} home into {t_name},{dmg_part}{mod_note}!"
                    )
                else:
                    dmg_part = f" for {total_dmg} {dtype_str} damage" if total_dmg > 0 else ""
                    out.append(
                        f"Critical hit! {a_name} strikes {t_name} true with {wep}{sa_note}{dmg_part}{mod_note}!"
                    )
            else:
                if self.style == "terse":
                    dmg_part = f" for {total_dmg} {dtype_str}" if total_dmg > 0 else ""
                    out.append(f"{a_name} hits {t_name} with {wep}{sa_note}{dmg_part}{mod_note}.")
                elif self.style == "cinematic":
                    verb = _det_pick(
                        ("carves into", "strikes", "connects solidly with", "lands a telling blow on"),
                        *seed_parts,
                        idx,
                    )
                    dmg_part = f", dealing {total_dmg} {dtype_str} damage" if total_dmg > 0 else ""
                    out.append(f"{a_name} {verb} {t_name} with {wep}{sa_note}{dmg_part}{mod_note}.")
                else:
                    dmg_part = f" for {total_dmg} {dtype_str} damage" if total_dmg > 0 else ""
                    out.append(f"{a_name} hits {t_name} with {wep}{sa_note}{dmg_part}{mod_note}.")
        return out

    def _narrate_non_attack_damage(
        self,
        damages: list[dict[str, Any]],
        actor_name: str,
        names: dict[str, str],
    ) -> list[str]:
        parts: list[str] = []
        for d in damages[:3]:
            t_name = _resolve_name(d.get("target_id"), names, "a foe")
            total = int(d.get("total_damage") or 0)
            dtype_str, mod_note = self._damage_detail(d)
            if total > 0:
                parts.append(f"{t_name} takes {total} {dtype_str} damage{mod_note}")
            elif mod_note:
                parts.append(f"{t_name} shrugs it off{mod_note}")
        if not parts:
            return []
        return ["; ".join(parts) + "."]

    @staticmethod
    def _damage_detail(dmg_ev: dict[str, Any] | None) -> tuple[str, str]:
        if not isinstance(dmg_ev, dict):
            return "", ""
        breakdown = dmg_ev.get("breakdown")
        if not isinstance(breakdown, list) or not breakdown:
            return "", ""
        types: list[str] = []
        mods: set[str] = set()
        for item in breakdown:
            if not isinstance(item, dict):
                continue
            dt = str(item.get("type") or "").strip().lower()
            if dt and dt not in types:
                types.append(dt)
            mod = str(item.get("modifier") or "normal").strip().lower()
            if mod in ("resistant", "immune", "vulnerable"):
                mods.add(mod)
        dtype_str = "/".join(types)
        mod_note = ""
        if "immune" in mods:
            mod_note = " (immune)"
        elif "vulnerable" in mods:
            mod_note = " (vulnerable)"
        elif "resistant" in mods:
            mod_note = " (resisted)"
        return dtype_str, mod_note

    @staticmethod
    def _narrate_mastery(
        mastery: str, actor_name: str, target_name: str, ev: dict[str, Any]
    ) -> str:
        if mastery == "cleave":
            return f"Cleave carries {actor_name}'s momentum into {target_name}!"
        if mastery == "graze":
            dmg = int(ev.get("damage") or 0)
            return (
                f"Graze still scrapes {target_name} for {dmg} damage."
                if dmg > 0
                else f"Graze still clips {target_name}."
            )
        if mastery == "nick":
            return f"Nick lets {actor_name} follow through with a swift off-hand strike."
        if mastery == "push":
            return f"Push drives {target_name} back across the floor."
        if mastery == "sap":
            return f"Sap throws {target_name} off balance for its next strike."
        if mastery == "slow":
            return f"Slow hampers {target_name}'s footing."
        if mastery == "topple":
            if ev.get("applied_condition") == "prone":
                return f"Topple knocks {target_name} flat on the ground!"
            return f"{target_name} keeps its footing against Topple."
        if mastery == "vex":
            return f"Vex leaves {target_name} wide open for {actor_name}'s next blow."
        return ""

    def narrate_short_rest(
        self, rest_record: dict[str, Any], context: dict[str, Any]
    ) -> str:
        self.last_source = "offline"
        ctx = sanitize_narration_context(context)
        clean_rest = sanitize_short_rest_for_narration(rest_record, ctx)
        taken = bool(clean_rest.get("taken", False))
        next_room = ctx.get("next_room_name")
        pc_names_raw = ctx.get("pc_names")
        pc_names: dict[str, str] = (
            {str(k): str(v) for k, v in pc_names_raw.items()}
            if isinstance(pc_names_raw, dict)
            else {}
        )

        if not taken:
            next_bit = f" toward {next_room}" if next_room else " deeper into the dungeon"
            if self.style == "terse":
                return sanitize_narration_text(f"No rest taken; the party presses on{next_bit}.")
            if self.style == "cinematic":
                return sanitize_narration_text(
                    f"With no time to spare, the party catches their breath on the move and pushes straight on{next_bit}."
                )
            return sanitize_narration_text(
                f"Skipping a rest, the adventurers steel themselves and press onward{next_bit}."
            )

        per_pc = clean_rest.get("per_pc")
        notes: list[str] = []
        if isinstance(per_pc, dict):
            for cid, rec in per_pc.items():
                if not isinstance(rec, dict):
                    continue
                name = _resolve_name(cid, pc_names, cid)
                gained = max(0, int(rec.get("hp_after", 0)) - int(rec.get("hp_before", 0)))
                hd_spent = int(rec.get("hit_dice_spent") or 0)
                res_rec = rec.get("resources_recovered") if isinstance(rec.get("resources_recovered"), dict) else {}
                slots_rec = rec.get("slots_recovered") if isinstance(rec.get("slots_recovered"), dict) else {}
                bits: list[str] = []
                if gained > 0:
                    hd_txt = f" ({hd_spent} HD)" if hd_spent > 0 else ""
                    bits.append(f"+{gained} HP{hd_txt}")
                if res_rec:
                    bits.append("class reserves restored")
                if slots_rec:
                    bits.append("arcane power renewed")
                if bits:
                    notes.append(f"{name}: {', '.join(bits)}")

        summary = "; ".join(notes[:4])
        next_bit = f" Ahead lies {next_room}." if next_room else ""
        if self.style == "terse":
            body = f"Short Rest: {summary}." if summary else "Short Rest taken; the party regroups."
            return sanitize_narration_text(body + next_bit)
        if self.style == "cinematic":
            body = (
                f"Beneath flickering torchlight, the party binds wounds and steadies their nerves — {summary}."
                if summary
                else "Beneath flickering torchlight, the party takes a quiet hour to bind wounds and steady their nerves."
            )
            return sanitize_narration_text(body + next_bit)
        body = (
            f"The party pauses for a Short Rest to tend wounds and recover ({summary})."
            if summary
            else "The party pauses for a Short Rest to tend wounds and catch their breath."
        )
        return sanitize_narration_text(body + next_bit)

    def narrate_finish(
        self, result: dict[str, Any], context: dict[str, Any]
    ) -> str:
        self.last_source = "offline"
        ctx = sanitize_narration_context(context)
        res = result if isinstance(result, dict) else {}
        winner = str(res.get("winner") or "draw").strip().lower()
        rounds = int(res.get("rounds") or 0)
        is_dungeon = str(res.get("kind") or "") == "dungeon_trace" or (
            res.get("total_rooms") is not None
        )
        title = (
            ctx.get("dungeon_name")
            or ctx.get("scenario_name")
            or ctx.get("room_name")
            or "the encounter"
        )
        rooms_cleared = res.get("rooms_cleared")
        total_rooms = res.get("total_rooms")
        room_summary = (
            f" ({rooms_cleared}/{total_rooms} rooms cleared)"
            if is_dungeon and rooms_cleared is not None and total_rooms is not None
            else ""
        )
        round_word = "round" if rounds == 1 else "rounds"
        round_phrase = f" after {rounds} {round_word}" if rounds > 0 else ""

        fallen = res.get("fallen_names") if isinstance(res.get("fallen_names"), list) else []
        fallen_bit = (
            f" {_join_names([str(n) for n in fallen])} did not rise from the field."
            if fallen
            else ""
        )

        if winner == "party":
            if self.style == "terse":
                return sanitize_narration_text(
                    f"Victory in {title}{room_summary}{round_phrase}."
                )
            if self.style == "cinematic":
                return sanitize_narration_text(
                    f"Silence settles over {title}{room_summary} as the last foe collapses{round_phrase}. "
                    f"The adventurers stand victorious amid the dust.{fallen_bit}"
                )
            return sanitize_narration_text(
                f"Victory! The party overcomes {title}{room_summary}{round_phrase}.{fallen_bit}"
            )

        if winner == "enemy":
            if self.style == "terse":
                return sanitize_narration_text(
                    f"Defeat in {title}{room_summary}{round_phrase}."
                )
            if self.style == "cinematic":
                return sanitize_narration_text(
                    f"The shadows close in over {title}{room_summary}{round_phrase}. "
                    f"The party has fallen, and the enemy claims the field."
                )
            return sanitize_narration_text(
                f"Defeat — the party is overwhelmed in {title}{room_summary}{round_phrase}."
            )

        # draw
        if self.style == "terse":
            return sanitize_narration_text(
                f"Stalemate in {title}{room_summary}{round_phrase}."
            )
        if self.style == "cinematic":
            return sanitize_narration_text(
                f"Exhausted and battered, both sides break off across {title}{room_summary}{round_phrase}, "
                f"leaving the battle unresolved."
            )
        return sanitize_narration_text(
            f"The clash in {title}{room_summary} ends in a hard-fought stalemate{round_phrase}."
        )


# ---------------------------------------------------------------------------
# LLMNarrator
# ---------------------------------------------------------------------------

_STYLE_GUIDANCE: dict[str, str] = {
    "classic": "Use evocative, balanced tabletop Dungeon Master prose in 1 to 2 sentences.",
    "terse": "Use crisp, punchy tactical callouts in 1 short sentence.",
    "cinematic": "Use vivid, atmospheric storytelling with heightened drama in 2 to 3 sentences.",
}


def _build_narrator_system_prompt(style: str) -> str:
    voice = _STYLE_GUIDANCE.get(style, _STYLE_GUIDANCE["classic"])
    return (
        "You are the Dungeon Master narrating a 5e 2024 tabletop combat encounter. "
        "STRICT RULES:\n"
        "1. Neuro-symbolic grounding: Narrate ONLY the adjudicated facts in the JSON payload. "
        "NEVER invent hits, misses, damage totals, rolls, spells, or conditions.\n"
        "2. Partial observability: NEVER reveal, state, or guess any enemy's exact HP, max HP, "
        "AC, save DC, or remaining spell slots. Use qualitative condition bands only.\n"
        f"3. Style: {voice} Output plain prose only — no JSON, no Markdown headings or code fences, "
        "no '[DM]' prefix."
    )


def _strip_llm_formatting(raw_text: str) -> str:
    text = str(raw_text or "").strip()
    fence = _CODE_FENCE_RE.search(text)
    if fence:
        text = fence.group(1).strip()
    text = _LEADING_DM_PREFIX_RE.sub("", text).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()
    return text


class LLMNarrator:
    """Single-shot, bounded-timeout LLM Dungeon Master with transparent offline fallback."""

    def __init__(
        self,
        driver_spec: str | dict[str, Any],
        *,
        style: str = "classic",
        api_base: str | None = None,
        api_key_env: str | None = None,
        api_key: str | None = None,
        temperature: float = DEFAULT_NARRATOR_TEMPERATURE,
        max_tokens: int = DEFAULT_NARRATOR_MAX_TOKENS,
        timeout_s: float = DEFAULT_NARRATOR_TIMEOUT_S,
        http_transport: HttpTransport | None = None,
        fallback: Narrator | None = None,
    ) -> None:
        self.style: str = _validate_style(style)
        if not isinstance(timeout_s, (int, float)) or isinstance(timeout_s, bool) or float(timeout_s) <= 0:
            raise ValueError(f"timeout_s must be > 0, got {timeout_s!r}.")
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens < 16:
            raise ValueError(f"max_tokens must be an int >= 16, got {max_tokens!r}.")

        driver = create_driver(
            driver_spec,
            api_base=api_base,
            api_key_env=api_key_env,
            api_key=api_key,
            temperature=float(temperature),
            max_tokens=int(max_tokens),
            timeout_s=float(timeout_s),
            http_transport=http_transport,
        )
        if not isinstance(driver, BaseLLMDriver):
            raise ValueError(
                f"LLMNarrator requires a live LLM provider spec (got non-LLM driver {driver_spec!r}). "
                "Use 'offline' for deterministic offline narration."
            )

        self._driver: BaseLLMDriver = driver
        self._explicit_api_key: str | None = api_key
        self.timeout_s: float = float(timeout_s)
        self.max_tokens: int = int(max_tokens)
        self.temperature: float = float(temperature)
        self.source: str = "llm"
        self.last_source: str = "llm"
        self.name: str = f"llm:{driver.name}:{self.style}"
        self._fallback: Narrator = fallback if fallback is not None else OfflineNarrator(style=self.style)
        self._recent_beats: list[str] = []

    def _secret_values(self) -> list[str]:
        vals: list[str] = []
        if self._explicit_api_key:
            vals.append(str(self._explicit_api_key))
        driver_explicit = getattr(self._driver, "_explicit_api_key", None)
        if driver_explicit:
            vals.append(str(driver_explicit))
        env_name = getattr(self._driver, "api_key_env", "")
        if env_name:
            env_val = os.environ.get(env_name, "")
            if env_val:
                vals.append(env_val)
        if isinstance(self._driver, AnthropicDriver):
            auth_val = os.environ.get(AnthropicDriver.AUTH_TOKEN_ENV, "")
            if auth_val:
                vals.append(auth_val)
        return vals

    def _remember(self, text: str) -> None:
        if text:
            self._recent_beats.append(text)
            if len(self._recent_beats) > _RECENT_BEATS_MAX:
                self._recent_beats = self._recent_beats[-_RECENT_BEATS_MAX:]

    def _call_llm_text(self, kind: str, payload_data: dict[str, Any]) -> str:
        system_prompt = _build_narrator_system_prompt(self.style)
        user_obj = {
            "kind": kind,
            "style": self.style,
            "recent_narration": list(self._recent_beats[-_RECENT_BEATS_MAX:]),
            "facts": payload_data,
        }
        user_prompt = json.dumps(user_obj, separators=(",", ":"), sort_keys=True)
        driver = self._driver_for_call()
        url, headers, payload = driver._build_request(system_prompt, user_prompt)
        # Re-apply narrator's bounded token cap so decision-driver MIN_MAX_TOKENS floors
        # (e.g. 4096 / Gemini 16384) do not let reasoning models bill thousands of tokens per beat.
        if isinstance(payload, dict):
            if "max_tokens" in payload:
                payload["max_tokens"] = self.max_tokens
            if "max_completion_tokens" in payload:
                payload["max_completion_tokens"] = self.max_tokens
            gen_cfg = payload.get("generationConfig")
            if isinstance(gen_cfg, dict) and "maxOutputTokens" in gen_cfg:
                gen_cfg["maxOutputTokens"] = self.max_tokens
        _assert_safe_llm_url(url)
        resp = driver._transport(url, headers, payload, self.timeout_s)
        raw_text, _usage = driver._parse_response(resp)
        return _strip_llm_formatting(raw_text)

    def _driver_for_call(self) -> BaseLLMDriver:
        return self._driver

    def _on_llm_error(self, exc: BaseException) -> None:
        """Called when a model call fails, before the offline fallback is used."""

    def _call_jev_choice(
        self,
        kind: str,
        payload_data: dict[str, Any],
        candidates: list[tuple[str, str]],
    ) -> str:
        assert isinstance(self._driver, JevDriver)
        if not candidates:
            return ""
        key = self._driver._resolve_api_key()
        headers: dict[str, str] = {}
        if key:
            _reject_control_chars_in_secret(key)
            headers["Authorization"] = f"Bearer {key}"
        criteria = {opt_name: opt_text for opt_name, opt_text in candidates}
        state_obj = {
            "kind": kind,
            "style": self.style,
            "recent_narration": list(self._recent_beats[-_RECENT_BEATS_MAX:]),
            "facts": payload_data,
        }
        url = f"{self._driver.api_base}/v1/systemone"
        payload = {
            "model": self._driver.model,
            "state": json.dumps(state_obj, separators=(",", ":"), sort_keys=True),
            "questions": {
                "narration": {
                    "type": "choice",
                    "instructions": (
                        f"Choose the best {self.style}-style Dungeon Master narration line "
                        "for the adjudicated 5e 2024 tabletop event in state."
                    ),
                    "criteria": criteria,
                }
            },
        }
        _assert_safe_llm_url(url)
        resp = self._driver._transport(url, headers, payload, self.timeout_s)
        answer = (resp.get("answers") or {}).get("narration")
        if not isinstance(answer, dict) or not isinstance(answer.get("probabilities"), dict):
            raise ValueError("Jev narrator response missing answers.narration.probabilities.")
        probs = answer["probabilities"]
        best_name = max(
            (name for name, _ in candidates),
            key=lambda n: float(probs.get(n, 0.0) or 0.0),
        )
        return criteria[best_name]

    def _jev_candidates(self, call_fn: Any) -> list[tuple[str, str]]:
        style_order = [self.style] + [s for s in DM_STYLES if s != self.style]
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for st in style_order:
            text = call_fn(OfflineNarrator(style=st))
            if isinstance(text, str) and text.strip() and text not in seen:
                seen.add(text)
                out.append((f"opt_{st}", text))
        return out[:3]

    def _generate_or_fallback(
        self,
        kind: str,
        payload_data: dict[str, Any],
        fallback_fn: Any,
        jev_candidate_fn: Any,
    ) -> str:
        secrets = self._secret_values()
        try:
            if isinstance(self._driver, JevDriver):
                candidates = self._jev_candidates(jev_candidate_fn)
                raw = self._call_jev_choice(kind, payload_data, candidates)
            else:
                raw = self._call_llm_text(kind, payload_data)
            cleaned = sanitize_narration_text(raw, secrets=secrets)
            if cleaned:
                self.last_source = "llm"
                self._remember(cleaned)
                return cleaned
        except Exception as exc:  # noqa: BLE001 - any failure falls back to offline text
            self._on_llm_error(exc)

        self.last_source = "offline"
        fb_raw = fallback_fn()
        fb_clean = sanitize_narration_text(fb_raw or "", secrets=secrets)
        self._remember(fb_clean)
        return fb_clean

    def narrate_scene(self, context: dict[str, Any]) -> str:
        clean_ctx = sanitize_narration_context(context)
        return self._generate_or_fallback(
            "scene",
            {"context": clean_ctx},
            lambda: self._fallback.narrate_scene(clean_ctx),
            lambda narr: narr.narrate_scene(clean_ctx),
        )

    def narrate_action(
        self, action_record: dict[str, Any], context: dict[str, Any]
    ) -> str | None:
        clean_ctx = sanitize_narration_context(context)
        clean_act = sanitize_action_for_narration(action_record, clean_ctx)
        if _should_skip_action(clean_act, self.style):
            return None
        res = self._generate_or_fallback(
            "action",
            {"action": clean_act, "context": clean_ctx},
            lambda: self._fallback.narrate_action(clean_act, clean_ctx),
            lambda narr: narr.narrate_action(clean_act, clean_ctx),
        )
        return res or None

    def narrate_short_rest(
        self, rest_record: dict[str, Any], context: dict[str, Any]
    ) -> str:
        clean_ctx = sanitize_narration_context(context)
        clean_rest = sanitize_short_rest_for_narration(rest_record, clean_ctx)
        return self._generate_or_fallback(
            "rest",
            {"rest": clean_rest, "context": clean_ctx},
            lambda: self._fallback.narrate_short_rest(clean_rest, clean_ctx),
            lambda narr: narr.narrate_short_rest(clean_rest, clean_ctx),
        )

    def narrate_finish(
        self, result: dict[str, Any], context: dict[str, Any]
    ) -> str:
        clean_ctx = sanitize_narration_context(context)
        clean_res = copy.deepcopy(result) if isinstance(result, dict) else {}
        return self._generate_or_fallback(
            "finish",
            {"result": clean_res, "context": clean_ctx},
            lambda: self._fallback.narrate_finish(clean_res, clean_ctx),
            lambda narr: narr.narrate_finish(clean_res, clean_ctx),
        )


# ---------------------------------------------------------------------------
# Broker-backed narrator (hosted playtest gateway, #217)
# ---------------------------------------------------------------------------

BROKER_NARRATOR_SPEC = "broker"
# Gemini counts thinking against maxOutputTokens, so a narrator-sized 220 can come back empty. The broker clamps
# this to `provider.max_tokens` and reserves the worst case against the caps; prose is still cut to MAX_NARRATION_CHARS.
BROKER_NARRATOR_MAX_TOKENS = 1024


class _NoPass(Exception):
    """No live run pass: narrate offline without calling anything."""


class BrokerNarrator(LLMNarrator):
    """`--narrator broker`: the AI DM for `srd-web --gateway` children.

    Every model call goes to the gateway's broker on the current run's pass (`set_pass`): its OpenAI-compatible
    base_url and run-scoped bearer, never a provider key. The broker pins the model, clamps `max_tokens` and meters
    the call against the per-run, per-tester-day and global-day caps, so narration shares the run's budget.

    Fail closed: without a pass, or after the broker refuses the pass (cap reached, run ended, unknown run), every
    beat is offline narration and nothing is called until the next pass. Any other failure falls back to offline
    text for that beat. A narrator error never reaches the game.
    """

    def __init__(
        self,
        *,
        style: str = "classic",
        temperature: float = DEFAULT_NARRATOR_TEMPERATURE,
        max_tokens: int = BROKER_NARRATOR_MAX_TOKENS,
        timeout_s: float = DEFAULT_NARRATOR_TIMEOUT_S,
        http_transport: HttpTransport | None = None,
    ) -> None:
        # The placeholder driver is never called: every call builds a driver from the live pass.
        super().__init__(
            "openai-compat:broker",
            style=style,
            api_base="http://127.0.0.1",
            api_key="",
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_s=timeout_s,
            http_transport=http_transport,
        )
        self.name = f"broker:{self.style}"
        self._http_transport = http_transport
        self._pass_lock = threading.Lock()
        self._pass: tuple[str, str, str] | None = None  # (base_url, bearer, model)
        self._refused = False

    def set_pass(self, base_url: str, bearer: str, model: str | None = None) -> None:
        _assert_safe_llm_url(str(base_url))
        with self._pass_lock:
            self._pass = (str(base_url).rstrip("/"), str(bearer), str(model or "broker"))
            self._refused = False

    def clear_pass(self) -> None:
        with self._pass_lock:
            self._pass = None
            self._refused = False

    @property
    def has_live_pass(self) -> bool:
        with self._pass_lock:
            return self._pass is not None and not self._refused

    def _driver_for_call(self) -> BaseLLMDriver:
        with self._pass_lock:
            live = None if self._refused else self._pass
        if live is None:
            raise _NoPass()
        base_url, bearer, model = live
        return OpenAICompatDriver(
            model,
            api_base=base_url,
            api_key=bearer,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            timeout_s=self.timeout_s,
            http_transport=self._http_transport,
        )

    def _on_llm_error(self, exc: BaseException) -> None:
        # 401/402/403 from the broker: the pass is spent, capped or gone. Stop calling until the next pass.
        if isinstance(exc, ProviderUnavailable):
            with self._pass_lock:
                self._refused = True

    def _secret_values(self) -> list[str]:
        vals = super()._secret_values()
        with self._pass_lock:
            if self._pass is not None and self._pass[1]:
                vals.append(self._pass[1])
        return vals


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def create_narrator(
    spec: str | dict[str, Any] | None,
    *,
    style: str = "classic",
    api_base: str | None = None,
    api_key_env: str | None = None,
    api_key: str | None = None,
    temperature: float = DEFAULT_NARRATOR_TEMPERATURE,
    max_tokens: int = DEFAULT_NARRATOR_MAX_TOKENS,
    timeout_s: float = DEFAULT_NARRATOR_TIMEOUT_S,
    http_transport: HttpTransport | None = None,
) -> Narrator | None:
    """Instantiate an OfflineNarrator, LLMNarrator, or None from a narrator spec."""
    norm_style = _validate_style(style)
    if spec is None:
        return None

    if isinstance(spec, str):
        norm = spec.strip()
        if not norm:
            raise ValueError("Narrator spec must not be empty.")
        if norm.lower() == "offline":
            return OfflineNarrator(style=norm_style)
        return LLMNarrator(
            norm,
            style=norm_style,
            api_base=api_base,
            api_key_env=api_key_env,
            api_key=api_key,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_s=timeout_s,
            http_transport=http_transport,
        )

    if isinstance(spec, dict):
        raw_kind = str(
            spec.get("driver") or spec.get("spec") or spec.get("type") or ""
        ).strip()
        if not raw_kind:
            raise ValueError(f"Narrator dict spec missing driver/spec/type: {spec!r}")
        if raw_kind.lower() == "offline":
            eff_style = _validate_style(spec.get("style", norm_style))
            return OfflineNarrator(style=eff_style)
        eff_style = _validate_style(spec.get("style", norm_style))
        return LLMNarrator(
            spec,
            style=eff_style,
            api_base=api_base,
            api_key_env=api_key_env,
            api_key=api_key,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_s=timeout_s,
            http_transport=http_transport,
        )

    raise ValueError(f"Unsupported narrator spec type: {type(spec).__name__}")


__all__ = [
    "DM_STYLES",
    "NARRATION_KINDS",
    "NARRATION_SOURCES",
    "DEFAULT_NARRATOR_TIMEOUT_S",
    "DEFAULT_NARRATOR_MAX_TOKENS",
    "DEFAULT_NARRATOR_TEMPERATURE",
    "MAX_NARRATION_CHARS",
    "Narrator",
    "OfflineNarrator",
    "LLMNarrator",
    "BrokerNarrator",
    "BROKER_NARRATOR_SPEC",
    "create_narrator",
    "make_narration_entry",
    "sanitize_narration_text",
    "sanitize_narration_context",
    "sanitize_action_for_narration",
]
