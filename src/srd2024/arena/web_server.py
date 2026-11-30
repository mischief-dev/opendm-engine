"""Local browser tabletop for 5e 2024 (SRD 5.2): the server behind `bin/srd-web`.

The browser is a thin client over the same contract as `bin/srd-arena play`.
A worker thread runs `run_interactive_session` unchanged, with a
`HumanDriver` whose `input_fn` blocks until the browser sends a command.
Every browser action is validated against the legal action menu and then
turned into the exact line a terminal player would type (`3`, `move 15 0`,
`r`, `e`, `say ...`, `save`, `quit`), so the engine stays the authority and a
trace played over the web has the same format as terminal play and replays
with `bin/srd-arena replay`.

Security model (local-only, single user):
- Binds only to 127.0.0.1. Any other host is refused.
- A per-launch random bearer token (`secrets`) gates every `/api/` call. The
  startup URL carries it in the fragment, which browsers never send.
- Host must be `127.0.0.1:<port>` or `localhost:<port>` (DNS-rebinding defense);
  a present Origin must match; cross-site fetch metadata is refused.
- POSTs need the token, a matching Origin, `Content-Type: application/json`,
  a Content-Length, and a small body. Unknown fields are refused.
- Static files come from a fixed in-memory allowlist read at launch, so no
  request path ever reaches the filesystem.
- `--save` and `--out-trace` paths are fixed at launch and keep the CLI's
  overwrite rule (`--force`).

Gateway mode (`--gateway --public-origin https://<host>`, #181) is for the
hosted playtest. One srd-web child runs per tester behind an authenticating
gateway. The child still binds 127.0.0.1 only. The public origin joins the
Host/Origin allowlist. The bearer token comes from `SRD_WEB_TOKEN`, which only
the gateway holds and injects, so the page carries no `#token`. The server
never prints that token. The token check is unchanged.

Strictly Python 3.11+ stdlib.
"""

from __future__ import annotations

import argparse
import copy
import hmac
import json
import os
import queue
import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from srd2024.engine.store import RulesStore

from .agents import BaseLLMDriver, ProviderUnavailable, _available_slots_map, create_driver, scrub_secrets
from .budget import MatchBudgetExceeded
from .builder import (
    MAX_BUILDER_BODY_BYTES,
    check_json_depth,
    compile_launch_payload,
    compute_encounter_budget,
    get_builder_catalog,
    import_builder_json,
    normalize_builder_payload,
    search_monsters,
    validate_pc_spec,
)
from .human import HumanDriver, _sanitize_hook_for_hud, build_human_action_menu
from .llm_seats import (
    LLMSeatDriver,
    LLMSeatProfile,
    SeatMemory,
    build_llm_profile_registry,
    is_llm_profile_id,
    make_llm_driver,
)
from .narrator import (
    BROKER_NARRATOR_SPEC,
    DM_STYLES,
    NARRATION_SOURCES,
    BrokerNarrator,
    LLMNarrator,
    create_narrator,
    make_narration_entry,
)
from .scenarios import load_scenario
from .gateway_child import (
    BROKER_CHILD_KEY_ENV,
    BROKER_URL_ENV,
    RUN_BEARER_ENV,
    RUN_ID_RE,
    BrokerClient,
    BrokerError,
    BrokerRefused,
    check_gateway_spec,
    is_llm_spec,
)
from .session import REACTION_POLICIES, load_session_checkpoint, run_interactive_session, save_session_checkpoint

BIND_HOST = "127.0.0.1"
MAX_BODY_BYTES = 8 * 1024
MAX_TEXT_CHARS = 300
MAX_COORD_FT = 1000
MAX_LOG_LINES = 20000
MAX_LOG_LINE_CHARS = 2000
MAX_LOG_PER_RESPONSE = 2000
MAX_NARRATION_ENTRIES = 2000
MAX_NARRATION_PER_RESPONSE = 200
MAX_NARRATION_QUEUE = 64
DEFAULT_WAIT_S = 20.0
GATEWAY_TOKEN_ENV = "SRD_WEB_TOKEN"
_GATEWAY_LOCK_TEXT = {
    "feedback_required": "Share feedback on your last AI run to unlock the next one.",
    "no_tokens": "You have no AI runs left for now. Offline play is still open.",
    "cap_reached": "Today's AI budget is used up. Offline play is still open.",
    "rate_limited": "Slow down a little, then try again.",
    "paused": "The playtest is paused right now.",
}
_GATEWAY_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,256}$")

REPO_ROOT = Path(__file__).resolve().parents[3]
WEB_ROOT = REPO_ROOT / "web"
DEFAULT_AUTO_TRACE_DIR = REPO_ROOT / "traces"

# URL path -> file under web/. Nothing else is served.
STATIC_FILES: dict[str, str] = {
    "/": "tabletop/index.html",
    "/index.html": "tabletop/index.html",
    "/tabletop.js": "tabletop/tabletop.js",
    "/tabletop-model.js": "tabletop/tabletop-model.js",
    "/builder-model.js": "tabletop/builder-model.js",
    "/builder-view.js": "tabletop/builder-view.js",
    "/feedback-model.js": "tabletop/feedback-model.js",
    "/feedback-view.js": "tabletop/feedback-view.js",
    "/narrator-view.js": "tabletop/narrator-view.js",
    "/tabletop.css": "tabletop/tabletop.css",
    "/styles.css": "styles.css",
    "/lib/board-view.js": "lib/board-view.js",
    "/lib/replay-model.js": "lib/replay-model.js",
    "/lib/replay-player.js": "lib/replay-player.js",
    "/lib/replay-view.js": "lib/replay-view.js",
    "/lib/router.js": "lib/router.js",
    "/lib/attribution.js": "lib/attribution.js",
}
_MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
}

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; object-src 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "no-store",
}

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f​-‏ -‮⁦-⁩﻿]")
_REJECTED_PREFIX = "! Rejected:"
# Lines the terminal loop would treat as a command rather than plain English.
_COMMAND_RE = re.compile(
    r"^(\d+|r|reroll|inspiration|heroic inspiration|heroic_inspiration|e|end|end_turn|end turn|pass|"
    r"stand|stand up|stand_up|status|map|hud|help|\?|h|save|quit|exit|q|say|move|mv|m)$"
    r"|^(say|move|mv|m)\s",
    re.IGNORECASE,
)
_STRUCTURED_KINDS = ("attack", "cast_spell", "class_feature", "dodge", "dash", "disengage", "help")
_INTENT_KEYS = {
    "type", "actor_id", "target_id", "target_ids", "weapon", "spell", "slot_level",
    "action", "ally_id", "offhand", "destination", "to", "stand_up", "as_reaction",
    "feature", "mode", "amount", "allocations", "move_to", "source",
}


class ApiError(Exception):
    """A request the API refuses, with its HTTP status."""

    def __init__(self, status: int, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = message
        self.extra = extra


@dataclass
class TabletopConfig:
    """Everything fixed at launch. The browser can change none of it."""

    scenario: str | dict[str, Any] | None = None
    play_as: str | None = None
    seat_overrides: list[str] | None = None
    party_agent: str | dict[str, Any] = "heuristic-tactical"
    enemy_agent: str | dict[str, Any] = "heuristic-tactical"
    nl_driver_spec: str | None = None
    api_base: str | None = None
    api_key_env: str | None = None
    temperature: float = 0.0
    seed: int = 42
    max_rounds: int | None = None
    max_actions_per_turn: int = 6
    max_retries_per_action: int = 2
    save_path: Path | None = None
    resume_path: Path | None = None
    out_trace: Path | None = None
    auto_trace_dir: Path | None = None
    save_build: Path | None = None
    force: bool = False
    builder_mode: bool = False
    dungeon: str | dict[str, Any] | None = None
    allow_short_rest: bool = True
    human_reactions: str = "manual"
    gateway: bool = False
    public_origin: str | None = None
    trace_dir: Path | None = None  # gateway mode: every finished run's trace goes here (#181)
    llm_profiles: dict[str, LLMSeatProfile] = field(default_factory=dict)
    seat_agents: dict[str, str] = field(default_factory=dict)
    seat_personas: dict[str, dict[str, str]] = field(default_factory=dict)
    narrator_spec: str | None = None
    dm_style: str = "classic"
    extra: dict[str, Any] = field(default_factory=dict)


def normalize_public_origin(raw: str) -> tuple[str, str]:
    """Validate a `--public-origin` value and return `(origin, host)` (#181).

    The value must be an `https://host[:port]` origin with no path, query, fragment
    or credentials. `host` is the Host header value a browser sends for it.
    """
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        raise ValueError("--public-origin must be an https:// origin such as https://play.example.")
    parts = urlsplit(raw)
    if parts.scheme != "https":
        raise ValueError("--public-origin must use https://.")
    if parts.path not in ("", "/") or parts.query or parts.fragment or "@" in parts.netloc:
        raise ValueError("--public-origin must be a bare origin: no path, query, fragment or credentials.")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("--public-origin has an invalid port.") from None
    hostname = (parts.hostname or "").lower()
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", hostname) or ".." in hostname:
        raise ValueError("--public-origin must name a DNS host.")
    host = hostname if port in (None, 443) else f"{hostname}:{port}"
    return f"https://{host}", host


def _clean_text(value: Any, *, label: str) -> str:
    if not isinstance(value, str):
        raise ApiError(400, f"'{label}' must be a string.")
    text = " ".join(_CONTROL_RE.sub(" ", value).split())
    if not text:
        raise ApiError(400, f"'{label}' must not be empty.")
    if len(text) > MAX_TEXT_CHARS:
        raise ApiError(400, f"'{label}' is longer than {MAX_TEXT_CHARS} characters.")
    return text


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _hud_line(text: str) -> str:
    text = str(text)
    return text if len(text) <= MAX_LOG_LINE_CHARS else text[: MAX_LOG_LINE_CHARS - 1] + "…"


def client_view(observation: dict[str, Any]) -> dict[str, Any]:
    """Whitelist the active seat's partial observation for the browser.

    The observation already hides opposing exact HP, AC, and slots; this copies
    only the fields the UI draws so nothing new can leak by accident.
    """
    me = observation.get("self") or {}
    res = me.get("turn_resources") or {}
    legal = observation.get("legal_actions") or {}
    enemies = list(observation.get("enemies") or [])
    enemy_names = [str(e.get("name") or "") for e in enemies if e.get("name")]
    conc = me.get("concentration")

    def _pos(p: Any) -> dict[str, int]:
        p = p if isinstance(p, dict) else {}
        return {"x": int(p.get("x", 0)), "y": int(p.get("y", 0))}

    def _conc(c: Any) -> str | None:
        return str(c.get("spell")) if isinstance(c, dict) and c.get("spell") else None

    slots = _available_slots_map(me) if isinstance(me.get("spellcasting"), dict) else {}
    view: dict[str, Any] = {
        "round": int(observation.get("round", 1)),
        "scenario": {
            "id": str((observation.get("scenario") or {}).get("id") or ""),
            "name": str((observation.get("scenario") or {}).get("name") or ""),
        },
        "self": {
            "id": str(me.get("id") or ""),
            "name": str(me.get("name") or ""),
            "side": str(me.get("side") or ""),
            "kind": str(me.get("kind") or ""),
            "position": _pos(me.get("position")),
            "hp": int(me.get("hp", 0)),
            "hp_max": int(me.get("hp_max", 0)),
            "temp_hp": int(me.get("temp_hp", 0)),
            "ac": int(me.get("effective_ac", me.get("ac", 10))),
            "speed_ft": int(me.get("speed_ft", 0)),
            "movement_remaining_ft": int(me.get("movement_remaining_ft", 0)),
            "conditions": [str(c) for c in me.get("conditions") or []],
            "concentration": _conc(conc),
            "effects": [str(e) for e in me.get("active_effects") or []],
            "heroic_inspiration": bool(me.get("heroic_inspiration", False)),
            "resources": {
                "action": bool(res.get("action")),
                "surge_action": bool(res.get("surge_action", False)),
                "bonus_action": bool(res.get("bonus_action")),
                "reaction": bool(res.get("reaction")),
                "attacks_remaining": int(res.get("attacks_remaining", 0) or 0),
            },
            "slots": {str(k): int(v) for k, v in sorted(slots.items())},
            "class_resources": copy.deepcopy(me.get("class_resources") or {}),
            "hit_dice": copy.deepcopy(me.get("hit_dice")),
            "death_saves": {
                "successes": int((me.get("death_saves") or {}).get("successes", 0)),
                "failures": int((me.get("death_saves") or {}).get("failures", 0)),
            },
            **(
                {"reaction_policy": str(me["reaction_policy"])}
                if isinstance(me.get("reaction_policy"), str) and me.get("reaction_policy")
                else {}
            ),
        },
        "allies": [
            {
                "id": str(a.get("id") or ""),
                "name": str(a.get("name") or ""),
                "position": _pos(a.get("position")),
                "hp": int(a.get("hp", 0)),
                "hp_max": int(a.get("hp_max", 1)),
                "ac": int(a.get("ac", 10)),
                "alive": bool(a.get("alive", False)),
                "conditions": [str(c) for c in a.get("conditions") or []],
                "concentration": _conc(a.get("concentration")),
                "effects": [str(e) for e in a.get("active_effects") or []],
            }
            for a in observation.get("allies") or []
        ],
        "enemies": [
            {
                "id": str(e.get("id") or ""),
                "name": str(e.get("name") or ""),
                "position": _pos(e.get("position")),
                "alive": bool(e.get("alive", False)),
                "hp_band": str(e.get("hp_band") or "unharmed"),
                "conditions": [str(c) for c in e.get("conditions") or []],
                "effects": [str(x) for x in e.get("visible_effects") or []],
            }
            for e in enemies
        ],
        "can_reroll": bool(legal.get("can_reroll", False)),
        "table_talk": [
            {
                "round": m.get("round"),
                "actor_name": str(m.get("actor_name") or m.get("actor_id") or ""),
                "message": str(m.get("message") or ""),
            }
            for m in observation.get("party_blackboard") or []
        ],
        "recent_events": [_sanitize_hook_for_hud(str(h), enemy_names) for h in observation.get("recent_events") or []],
        "retry_feedback": str(observation["retry_feedback"]) if observation.get("retry_feedback") else None,
    }
    raw_bounds = observation.get("bounds")
    if isinstance(raw_bounds, dict) and all(k in raw_bounds for k in ("min_x", "min_y", "max_x", "max_y")):
        view["bounds"] = {
            "min_x": int(raw_bounds["min_x"]),
            "min_y": int(raw_bounds["min_y"]),
            "max_x": int(raw_bounds["max_x"]),
            "max_y": int(raw_bounds["max_y"]),
        }
    raw_terrain = observation.get("terrain")
    if isinstance(raw_terrain, dict):
        view["terrain"] = {
            "walls": [[int(p[0]), int(p[1])] for p in (raw_terrain.get("walls") or []) if isinstance(p, (list, tuple)) and len(p) == 2],
            "difficult_terrain": [
                [int(p[0]), int(p[1])] for p in (raw_terrain.get("difficult_terrain") or []) if isinstance(p, (list, tuple)) and len(p) == 2
            ],
            "cover": [
                {"x": int(c["x"]), "y": int(c["y"]), "kind": str(c["kind"])}
                for c in (raw_terrain.get("cover") or [])
                if isinstance(c, dict) and "x" in c and "y" in c and str(c.get("kind")) in ("half", "three_quarters")
            ],
        }
    return view


def _slug_title(value: Any) -> str:
    """`subclasses:life-domain` -> `Life Domain`."""
    slug = str(value or "").split(":")[-1]
    return " ".join(w.capitalize() for w in re.split(r"[-_ ]+", slug) if w)


def party_class_info(statblock: dict[str, Any]) -> dict[str, Any]:
    """Class, level and subclass labels for a PC card, token tooltip and status panel."""
    cls = _slug_title(statblock.get("class"))
    level = int(statblock.get("level", 1) or 1)
    sub = _slug_title(statblock.get("subclass")) if statblock.get("subclass") else None
    label = f"{cls} {level}" + (f" ({sub})" if sub else "")
    return {"class": cls, "level": level, "subclass": sub, "label": label}


def character_sheet(entry: dict[str, Any], view: dict[str, Any]) -> dict[str, Any]:
    """Read-only sheet for one party PC: the compiled statblock plus what the seat's view shows live.

    `entry` is the compiled scenario combatant (`{id, name, statblock}`). Live HP, AC, conditions and effects come
    from the browser view, so the sheet never shows more than the seat already sees: the active PC's own slots,
    class resources, Hit Dice and Heroic Inspiration are live; another party member's are the statblock maximums.
    """
    sb = entry.get("statblock") or {}
    cid = str(entry.get("id") or "")
    me = view.get("self") or {}
    live_self = str(me.get("id") or "") == cid
    ally = next((a for a in view.get("allies") or [] if str(a.get("id") or "") == cid), None)
    live = me if live_self else (ally or {})
    abilities = sb.get("abilities") or {}
    mods = sb.get("ability_mods") or {}
    saves = sb.get("saving_throws") or {}
    save_prof = {str(x).split(":")[-1] for x in sb.get("save_proficiencies") or []}
    skill_prof = {str(x).split(":")[-1] for x in sb.get("skill_proficiencies") or []}
    sc = sb.get("spellcasting") if isinstance(sb.get("spellcasting"), dict) else None
    spellcasting = None
    if sc is not None:
        slots_max = {str(k): int(v) for k, v in (sc.get("slots") or {}).items()}
        spellcasting = {
            "ability": str(sc.get("ability") or ""),
            "save_dc": int(sc.get("spell_save_dc", 0) or 0),
            "attack_bonus": int(sc.get("spell_attack_bonus", 0) or 0),
            "cantrips": [str(x) for x in sc.get("cantrips") or []],
            "prepared_spells": [str(x) for x in sc.get("prepared_spells") or []],
            "slots_max": slots_max,
            "slots": {str(k): int(v) for k, v in (me.get("slots") or {}).items()} if live_self else None,
        }
    res_max = sb.get("class_resources_max") or {}
    if live_self and isinstance(me.get("class_resources"), dict) and me.get("class_resources"):
        resources = {
            str(k): {"remaining": int(v.get("remaining", 0)), "max": int(v.get("max", 0))}
            for k, v in me["class_resources"].items()
            if isinstance(v, dict)
        }
    else:
        resources = {str(k): {"remaining": None, "max": int(v.get("max", 0))} for k, v in res_max.items() if isinstance(v, dict)}
    weapons = []
    for w in sb.get("weapon_profiles") or []:
        if not isinstance(w, dict):
            continue
        bonus = int(w.get("damage_bonus", 0) or 0)
        dmg = f"{w.get('damage_dice') or '0'}{f'+{bonus}' if bonus > 0 else (str(bonus) if bonus < 0 else '')}"
        weapons.append(
            {
                "name": str(w.get("name") or w.get("slug") or ""),
                "attack_bonus": int(w.get("attack_bonus", 0) or 0),
                "damage": f"{dmg} {w.get('damage_type') or ''}".strip(),
                "properties": [str(x) for x in w.get("properties") or []],
                "mastery": str(w.get("mastery")) if w.get("mastery") and w.get("mastery_active") else None,
                "range": (
                    f"{w.get('range_normal_ft')}/{w.get('range_long_ft')} ft"
                    if w.get("range_normal_ft")
                    else f"reach {int(w.get('reach_ft') or 5)} ft"
                ),
            }
        )
    feat_sc = []
    for b in sb.get("feat_spellcasting") or []:
        if isinstance(b, dict):
            feat_sc.append(
                {
                    "feat": str(b.get("feat") or ""),
                    "list": str(b.get("list") or ""),
                    "ability": str(b.get("ability") or ""),
                    "save_dc": int(b.get("save_dc", 0) or 0),
                    "attack_bonus": int(b.get("attack_bonus", 0) or 0),
                    "cantrips": [str(x) for x in b.get("cantrips") or []],
                    "spells": [str(x) for x in b.get("spells") or []],
                    "free_casts_max": {str(k): int(v) for k, v in (b.get("free_casts") or {}).items()},
                }
            )
    return {
        "id": cid,
        "name": str(entry.get("name") or sb.get("name") or cid),
        **party_class_info(sb),
        "species": _slug_title(sb.get("species")),
        "subspecies": _slug_title(sb.get("subspecies")) if sb.get("subspecies") else None,
        "background": _slug_title(sb.get("background")),
        "size": str(sb.get("size") or "Medium"),
        "proficiency_bonus": int(sb.get("proficiency_bonus", 2) or 2),
        "abilities": [
            {
                "key": ab,
                "score": int(abilities.get(ab, 10)),
                "mod": int(mods.get(ab, 0)),
                "save": int(saves.get(ab, mods.get(ab, 0))),
                "save_proficient": ab in save_prof,
            }
            for ab in ("str", "dex", "con", "int", "wis", "cha")
        ],
        "skills": [
            {"key": str(k), "bonus": int(v), "proficient": str(k) in skill_prof}
            for k, v in sorted((sb.get("skills") or {}).items())
        ],
        "ac": int(live.get("ac", sb.get("ac", 10))),
        "ac_breakdown": str(sb.get("ac_breakdown") or ""),
        "hp": int(live.get("hp", sb.get("hp_max", 0))),
        "hp_max": int(sb.get("hp_max", 0)),
        "temp_hp": int(live.get("temp_hp", 0) or 0),
        "speed_ft": int(sb.get("speed_ft", 30)),
        "initiative": int(sb.get("initiative", 0) or 0),
        "passive_perception": int(sb.get("passive_perception", 10) or 10),
        "darkvision_ft": int((sb.get("senses") or {}).get("darkvision_ft", 0) or 0),
        "damage_resistances": [str(x) for x in sb.get("damage_resistances") or []],
        "features": [str(x) for x in sb.get("features") or []],
        "feats": [str(x) for x in sb.get("feats") or []],
        "traits": [str(x) for x in sb.get("traits") or []],
        "extra_attacks": int(sb.get("extra_attacks", 1) or 1),
        "weapons": weapons,
        "spellcasting": spellcasting,
        "feat_spellcasting": feat_sc,
        "resources": resources,
        "hit_dice": copy.deepcopy(me.get("hit_dice")) if live_self else None,
        "heroic_inspiration": bool(me.get("heroic_inspiration", False)) if live_self else None,
        "conditions": [str(c) for c in live.get("conditions") or []],
        "concentration": live.get("concentration"),
        "effects": [str(e) for e in live.get("effects") or []],
        "alive": bool(live.get("alive", True)),
        "live": "self" if live_self else ("ally" if ally is not None else "none"),
    }


def _menu_for_client(menu: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "index": int(m["index"]),
            "category": str(m.get("category") or ""),
            "label": str(m.get("label") or ""),
            "summary": str(m.get("summary") or ""),
            "intent": copy.deepcopy(m.get("intent") or {}),
            "meta": copy.deepcopy(m.get("meta") or {}),
        }
        for m in menu
    ]


class WebHumanDriver(HumanDriver):
    """`HumanDriver` that publishes each decision point to the web session first.

    `decide()` is the terminal driver's own loop; this only records the
    observation and menu the player is choosing from, and reports parse-level
    rejections, so web and terminal play take identical decisions.
    """

    def __init__(self, session: "TabletopSession", **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._session = session

    def decide(self, observation: dict[str, Any]):  # type: ignore[override]
        menu = build_human_action_menu(observation, self._rules)
        self._session._publish_decision(observation, menu)
        return super().decide(observation)

    def _record_rejected(
        self, observation: dict[str, Any], actor_id: str, text: str, reason: str, *, nl: bool = False
    ) -> None:
        super()._record_rejected(observation, actor_id, text, reason, nl=nl)
        self._session._note_rejection(reason)


class _AsyncWebNarrator:
    """Non-blocking FIFO proxy for LLMNarrator inside TabletopSession."""

    def __init__(self, session: "TabletopSession", delegate: LLMNarrator) -> None:
        self._session = session
        self.style = delegate.style
        self.source = delegate.source
        self.last_source = delegate.last_source

    def narrate_scene(self, context: dict[str, Any]) -> None:
        self._session._enqueue_narration(
            "scene",
            int(context.get("round") or 1),
            context.get("room_index"),
            "narrate_scene",
            (copy.deepcopy(context),),
        )
        return None

    def narrate_action(self, action_record: dict[str, Any], context: dict[str, Any]) -> None:
        round_raw = action_record.get("round", context.get("round"))
        round_num = int(round_raw) if round_raw is not None else None
        self._session._enqueue_narration(
            "action",
            round_num,
            context.get("room_index"),
            "narrate_action",
            (copy.deepcopy(action_record), copy.deepcopy(context)),
        )
        return None

    def narrate_short_rest(self, rest_record: dict[str, Any], context: dict[str, Any]) -> None:
        self._session._enqueue_narration(
            "rest",
            None,
            context.get("room_index"),
            "narrate_short_rest",
            (copy.deepcopy(rest_record), copy.deepcopy(context)),
        )
        return None

    def narrate_finish(self, result: dict[str, Any], context: dict[str, Any]) -> None:
        round_raw = result.get("rounds")
        round_num = int(round_raw) if round_raw is not None else None
        self._session._enqueue_narration(
            "finish",
            round_num,
            context.get("room_index"),
            "narrate_finish",
            (copy.deepcopy(result), copy.deepcopy(context)),
        )
        return None


class TabletopSession:
    """One interactive table, run on a worker thread, driven by HTTP requests."""

    def __init__(
        self,
        config: TabletopConfig,
        *,
        rules: RulesStore,
        nl_driver: BaseLLMDriver | None = None,
        broker: Any = None,
        llm_http_transport: Any = None,
        narrator: Any = None,
    ) -> None:
        if not isinstance(config.human_reactions, str) or config.human_reactions not in REACTION_POLICIES:
            raise ValueError(
                f"human_reactions must be one of {', '.join(REACTION_POLICIES)}, got {config.human_reactions!r}."
            )
        if not isinstance(config.dm_style, str) or config.dm_style not in DM_STYLES:
            raise ValueError(
                f"dm_style must be one of {', '.join(DM_STYLES)}, got {config.dm_style!r}."
            )
        self.config = config
        self.rules = rules
        self.nl_driver = nl_driver
        self.broker = broker  # gateway mode: the playtest broker client (gateway_child.BrokerClient)
        self._gw_grant: dict[str, Any] | None = None  # the open run pass, kept across a save-and-resume
        self.gateway_lock: dict[str, Any] | None = None  # why the broker refused the last run, for the UI
        self._last_exc: BaseException | None = None
        self._offline_runs = 0
        self._llm_http_transport = llm_http_transport
        self.narrator = narrator if narrator is not None else build_narrator(config)
        self._cv = threading.Condition()
        self._narration: list[dict[str, Any]] = []
        self._narration_seq = 0
        self._narration_epoch = 0
        self._narration_pending = 0
        self._narrator_queue: queue.Queue[Any] = queue.Queue(maxsize=MAX_NARRATION_QUEUE)
        self._narrator_thread: threading.Thread | None = None
        self._async_narrator: _AsyncWebNarrator | None = None
        if isinstance(self.narrator, LLMNarrator):
            self._async_narrator = _AsyncWebNarrator(self, self.narrator)
            self._narrator_thread = threading.Thread(
                target=self._narrator_worker,
                name="srd-web-narrator",
                daemon=True,
            )
            self._narrator_thread.start()
        self.status = "builder" if config.builder_mode else "ready"  # builder | ready | running | awaiting_input | short_rest | finished | paused | error
        self._pending: str | None = None
        self._pending_rest: dict[str, Any] | None = None
        self._last_rest_record: dict[str, Any] | None = None
        self.dungeon_progress: dict[str, Any] | None = None
        self._abort = False
        self._decision_id = 0
        self._view: dict[str, Any] | None = None
        self._menu: list[dict[str, Any]] = []
        self._party_entries: dict[str, dict[str, Any]] = {}  # compiled party PCs, for sheets and class labels
        self._seat_thinking: dict[str, Any] | None = None
        self._seat_fallbacks: dict[str, dict[str, Any]] = {}
        self._log: list[dict[str, Any]] = []
        self._log_seq = 0
        self._rejections: list[tuple[int, str]] = []
        self._thread: threading.Thread | None = None
        self.transcript: dict[str, Any] | None = None
        self.error: str | None = None
        self.notice: str | None = None
        self.pause_reason: str | None = None
        self.trace_written = False
        self.trace_autosaved = False
        self.trace_path: str | None = None
        self._trace_owned_by_launch = False
        self.build_written = False
        self._build_owned_by_launch = False
        self.checkpoint_written = False
        self._last_builder_payload: dict[str, Any] | None = None
        self._last_compiled_build: dict[str, Any] | None = None
        self._resume_from: Path | None = config.resume_path
        self._scenario_name = "Custom Builder" if config.builder_mode else ""
        self._scenario_id = "builder" if config.builder_mode else ""
        if config.scenario is not None:
            try:
                compiled = load_scenario(config.scenario, rules)
                self._scenario_name, self._scenario_id = str(compiled["name"]), str(compiled["id"])
            except Exception:  # validated again when the session starts
                pass
        elif config.dungeon is not None:
            if isinstance(config.dungeon, dict):
                self._scenario_name = str(config.dungeon.get("name") or "Custom Dungeon")
                self._scenario_id = str(config.dungeon.get("id") or "custom-dungeon")
            else:
                self._scenario_name = str(config.dungeon)
                self._scenario_id = str(config.dungeon)
        elif config.resume_path is not None:
            ckpt = load_session_checkpoint(config.resume_path)
            self._scenario_name = str(ckpt["scenario"].get("name") or "")
            self._scenario_id = str(ckpt["scenario"].get("id") or "")

    # ---- worker-thread hooks -------------------------------------------------

    def _output(self, text: Any) -> None:
        with self._cv:
            for line in str(text).split("\n"):
                self._log_seq += 1
                self._log.append({"seq": self._log_seq, "text": _hud_line(line)})
            if len(self._log) > MAX_LOG_LINES:
                del self._log[: len(self._log) - MAX_LOG_LINES]

    def _session_narrator(self) -> Any:
        if self._async_narrator is not None:
            return self._async_narrator
        return self.narrator

    def _record_narration(self, entry: dict[str, Any]) -> None:
        if not isinstance(entry, dict):
            return
        with self._cv:
            self._narration_seq += 1
            stored = dict(entry)
            stored["seq"] = self._narration_seq
            self._narration.append(stored)
            if len(self._narration) > MAX_NARRATION_ENTRIES:
                del self._narration[: len(self._narration) - MAX_NARRATION_ENTRIES]

    def _enqueue_narration(
        self,
        kind: str,
        round_num: int | None,
        room_index: int | None,
        method_name: str,
        args_copy: tuple[Any, ...],
    ) -> None:
        with self._cv:
            epoch = self._narration_epoch
            self._narration_pending += 1
        item = (epoch, kind, round_num, room_index, method_name, args_copy)
        try:
            self._narrator_queue.put_nowait(item)
        except queue.Full:
            try:
                self._narrator_queue.get_nowait()
                with self._cv:
                    if self._narration_pending > 0:
                        self._narration_pending -= 1
            except queue.Empty:
                pass
            try:
                self._narrator_queue.put_nowait(item)
            except queue.Full:
                with self._cv:
                    if self._narration_pending > 0:
                        self._narration_pending -= 1

    def _drain_narration_queue(self) -> None:
        while True:
            try:
                self._narrator_queue.get_nowait()
            except queue.Empty:
                break

    def _reset_narration_epoch(self) -> None:
        """Advance narration epoch and drop queued stale beats (call under `self._cv`)."""
        self._narration_epoch += 1
        self._drain_narration_queue()
        self._narration_pending = 0

    def _narrator_worker(self) -> None:
        while True:
            item = self._narrator_queue.get()
            if item is None:
                return
            epoch, kind, round_num, room_index, method_name, args_copy = item
            with self._cv:
                if epoch != self._narration_epoch:
                    continue
            text: str | None = None
            try:
                fn = getattr(self.narrator, method_name)
                raw = fn(*args_copy)
                if isinstance(raw, str) and raw.strip():
                    text = raw
            except Exception:
                text = None
            with self._cv:
                if epoch != self._narration_epoch:
                    continue
                if text:
                    source = str(
                        getattr(self.narrator, "last_source", None)
                        or getattr(self.narrator, "source", "offline")
                        or "offline"
                    )
                    if source not in NARRATION_SOURCES:
                        source = "offline"
                    self._narration_seq += 1
                    entry = make_narration_entry(
                        self._narration_seq,
                        kind,
                        text,
                        source=source,
                        round=round_num,
                        room_index=room_index,
                    )
                    if entry["text"]:
                        self._narration.append(entry)
                        if len(self._narration) > MAX_NARRATION_ENTRIES:
                            del self._narration[: len(self._narration) - MAX_NARRATION_ENTRIES]
                if self._narration_pending > 0:
                    self._narration_pending -= 1

    def _narrate_dungeon_beat(
        self,
        kind: str,
        method_name: str,
        payload: dict[str, Any],
        ctx: dict[str, Any],
        *,
        round_num: int | None,
        room_index: int | None,
    ) -> None:
        narrator_obj = self._session_narrator()
        if narrator_obj is None:
            return
        try:
            fn = getattr(narrator_obj, method_name)
            text = fn(copy.deepcopy(payload), ctx)
            if isinstance(text, str) and text.strip():
                source = str(
                    getattr(narrator_obj, "last_source", None)
                    or getattr(narrator_obj, "source", "offline")
                    or "offline"
                )
                if source not in NARRATION_SOURCES:
                    source = "offline"
                entry = make_narration_entry(
                    1,
                    kind,
                    text,
                    source=source,
                    round=round_num,
                    room_index=room_index,
                )
                if entry["text"]:
                    self._record_narration(entry)
        except Exception:
            pass

    def _input(self, _prompt: str) -> str:
        with self._cv:
            self.status = "awaiting_input"
            self._cv.notify_all()
            while self._pending is None and not self._abort:
                self._cv.wait()
            if self._abort:
                self.status = "running"
                # The terminal driver turns Ctrl-C into a `quit` pause (and saves when --save is set).
                raise KeyboardInterrupt
            text, self._pending = self._pending, None
            self.status = "running"
            return text

    def _set_party_entries(self, combatants: list[dict[str, Any]]) -> None:
        entries = {
            str(c["id"]): copy.deepcopy(c)
            for c in combatants
            if isinstance(c, dict) and c.get("id") and isinstance(c.get("statblock"), dict)
            and str(c.get("side") or "party") == "party"
        }
        with self._cv:
            self._party_entries = entries

    def _party_viewer(self) -> bool:
        """Sheets and class labels only go to a human who plays the party side alone, never to a DM seat.

        Decided from the launch seats (so the Short Rest screen works before this seat's first turn) and, once a
        seat has been up, from its view too. A human seat on the enemy side anywhere turns it off.
        """
        if not self._party_entries:
            return False
        role = str(self.config.play_as or "").strip()
        if role.lower() == "dm" or (role and role.lower() != "party" and role not in self._party_entries):
            return False
        for raw in self.config.seat_overrides or []:
            cid, _, spec = str(raw).partition("=")
            if spec.strip().lower() == "human" and cid.strip() not in self._party_entries:
                return False
        if isinstance(self._view, dict):
            return str((self._view.get("self") or {}).get("side") or "") == "party"
        return True

    def party_sheet(self, cid: str) -> dict[str, Any]:
        """Read-only character sheet for a party PC (#335). Never touches the game state or the trace."""
        with self._cv:
            if not self._party_viewer():
                raise ApiError(403, "Character sheets are only shown to party seats.")
            entry = self._party_entries.get(cid)
            if entry is None:
                raise ApiError(404, f"No party character sheet for '{cid}'.")
            summary = ((self.dungeon_progress or {}).get("party_summary") or {}).get(cid)
            if self.status == "short_rest" and isinstance(summary, dict):
                # Between rooms the carryover is the live record (HP, slots, resources, conditions).
                conds = [
                    str(c.get("condition") if isinstance(c, dict) else c).split(":")[-1]
                    for c in summary.get("conditions") or []
                ]
                live_self = {
                    "id": cid,
                    "hp": int(summary.get("hp", 0)),
                    "temp_hp": int(summary.get("temp_hp", 0)),
                    "alive": bool(summary.get("alive", True)),
                    "conditions": conds,
                    "slots": {str(k): int(v) for k, v in (summary.get("slots") or {}).items()},
                    "class_resources": copy.deepcopy(summary.get("class_resources") or {}),
                    "hit_dice": copy.deepcopy(summary.get("hit_dice")),
                    "heroic_inspiration": bool(summary.get("heroic_inspiration", False)),
                }
                return character_sheet(entry, {"self": live_self, "allies": []})
            if self._view is None:
                raise ApiError(409, "No seat you control has been up yet, so there is no sheet to show.")
            return character_sheet(entry, self._view)

    def _publish_decision(self, observation: dict[str, Any], menu: list[dict[str, Any]]) -> None:
        with self._cv:
            self._decision_id += 1
            self._view = client_view(observation)
            self._menu = _menu_for_client(menu)

    def _note_rejection(self, reason: str) -> None:
        with self._cv:
            self._rejections.append((self._log_seq, scrub_secrets(str(reason))))

    def _new_driver(self) -> WebHumanDriver:
        return WebHumanDriver(
            self,
            rules=self.rules,
            input_fn=self._input,
            output_fn=self._output,
            nl_driver=self.nl_driver,
            show_hud=False,
        )

    def _on_seat_status(self, event: dict[str, Any]) -> None:
        phase = str(event.get("phase") or "")
        with self._cv:
            if phase == "thinking":
                self._seat_thinking = {
                    "actor_id": str(event.get("actor_id") or ""),
                    "actor_name": str(event.get("actor_name") or ""),
                    "profile_id": str(event.get("profile_id") or ""),
                    "label": str(event.get("label") or ""),
                }
            elif phase == "idle":
                if self._seat_thinking is None or self._seat_thinking.get("actor_id") == str(event.get("actor_id") or ""):
                    self._seat_thinking = None
            elif phase == "fallback":
                aid = str(event.get("actor_id") or event.get("profile_id") or "seat")
                prev = self._seat_fallbacks.get(aid)
                count = int(prev["count"]) + 1 if prev else 1
                self._seat_fallbacks[aid] = {
                    "actor_id": str(event.get("actor_id") or ""),
                    "actor_name": str(event.get("actor_name") or aid),
                    "profile_id": str(event.get("profile_id") or ""),
                    "label": str(event.get("label") or ""),
                    "reason": str(event.get("reason") or "provider error"),
                    "count": count,
                }
            self._cv.notify_all()

    def _clear_seat_activity(self) -> None:
        self._seat_thinking = None
        self._seat_fallbacks = {}

    def _make_llm_driver(
        self,
        profile: LLMSeatProfile,
        *,
        actor_id: str | None = None,
        persona: str = "",
        persona_note: str = "",
        memory: SeatMemory | None = None,
        seed: int | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
    ) -> LLMSeatDriver:
        """Single construction seam for live LLM seat drivers (#180, shared with #181 gateway mode)."""
        eff_base = base_url
        eff_key = api_key
        if self.config.gateway:
            if self._gw_grant is None:
                raise BrokerError("Gateway run pass missing for live LLM seat.")
            eff_base = str(self._gw_grant["base_url"])
            eff_key = str(self._gw_grant["run_bearer"])
        return make_llm_driver(
            profile,
            rules=self.rules,
            seed=int(self.config.seed if seed is None else seed),
            actor_id=actor_id,
            persona=persona,
            persona_note=persona_note,
            memory=memory,
            on_status=self._on_seat_status,
            output_fn=self._output,
            base_url=eff_base,
            api_key=eff_key,
            http_transport=self._llm_http_transport,
            reraise_provider_errors=bool(self.config.gateway),
        )

    def _lookup_llm_profile(self, spec: Any) -> LLMSeatProfile | None:
        if not is_llm_profile_id(spec):
            return None
        prof = self.config.llm_profiles.get(str(spec))
        if prof is None:
            raise ValueError(f"Unknown LLM seat profile {spec!r}.")
        return prof

    def _resolve_runtime_drivers(
        self,
        combatants: list[dict[str, Any]],
        *,
        persistent_party: dict[str, LLMSeatDriver] | None = None,
        seed: int | None = None,
    ) -> tuple[Any, Any, dict[str, Any] | list[str] | None]:
        """Resolve `llm:<slug>` profiles and per-PC bindings into runtime drivers for one encounter/room."""
        cfg = self.config
        eff_seed = int(cfg.seed if seed is None else seed)
        present_ids = {str(c["id"]) for c in combatants if isinstance(c, dict) and c.get("id")}
        party_ids = [
            str(c["id"])
            for c in combatants
            if isinstance(c, dict) and c.get("id") and str(c.get("side") or "party") == "party"
        ]
        play_as = str(cfg.play_as or "").strip()

        def _is_human_seat(cid: str, side: str) -> bool:
            if play_as == "party":
                return side == "party"
            if play_as == "dm":
                return side == "enemy"
            return bool(play_as and cid == play_as)

        raw_overrides: dict[str, Any] = {}
        if isinstance(cfg.seat_overrides, dict):
            raw_overrides.update(cfg.seat_overrides)
        elif isinstance(cfg.seat_overrides, list):
            for entry in cfg.seat_overrides:
                if isinstance(entry, str) and "=" in entry:
                    cid, _, spec = entry.partition("=")
                    raw_overrides[cid.strip()] = spec.strip()
        for cid, agent_spec in (cfg.seat_agents or {}).items():
            if cid not in raw_overrides:
                raw_overrides[cid] = agent_spec

        # If party_agent is an LLM profile (or a PC has a persona/override), create per-PC LLMSeatDriver instances
        # so each companion gets its own persona and cross-room SeatMemory.
        party_profile = self._lookup_llm_profile(cfg.party_agent)
        enemy_profile = self._lookup_llm_profile(cfg.enemy_agent)

        resolved_overrides: dict[str, Any] = {}
        for cid in sorted(present_ids):
            side = "party" if cid in party_ids else "enemy"
            if _is_human_seat(cid, side):
                continue
            ov = raw_overrides.get(cid)
            if ov is not None:
                if ov == "human":
                    resolved_overrides[cid] = ov
                    continue
                prof = self._lookup_llm_profile(ov)
                if prof is not None:
                    p_meta = (cfg.seat_personas or {}).get(cid) or {}
                    if persistent_party is not None and side == "party" and cid in persistent_party:
                        resolved_overrides[cid] = persistent_party[cid]
                    else:
                        drv = self._make_llm_driver(
                            prof,
                            actor_id=cid,
                            persona=str(p_meta.get("persona") or ""),
                            persona_note=str(p_meta.get("persona_note") or ""),
                            seed=eff_seed,
                        )
                        if persistent_party is not None and side == "party":
                            persistent_party[cid] = drv
                        resolved_overrides[cid] = drv
                else:
                    resolved_overrides[cid] = ov
            elif side == "party" and party_profile is not None:
                p_meta = (cfg.seat_personas or {}).get(cid) or {}
                if persistent_party is not None and cid in persistent_party:
                    resolved_overrides[cid] = persistent_party[cid]
                else:
                    drv = self._make_llm_driver(
                        party_profile,
                        actor_id=cid,
                        persona=str(p_meta.get("persona") or ""),
                        persona_note=str(p_meta.get("persona_note") or ""),
                        seed=eff_seed,
                    )
                    if persistent_party is not None:
                        persistent_party[cid] = drv
                    resolved_overrides[cid] = drv

        party_agent_out: Any = "heuristic-tactical" if party_profile is not None else cfg.party_agent
        enemy_agent_out: Any = (
            self._make_llm_driver(enemy_profile, seed=eff_seed) if enemy_profile is not None else cfg.enemy_agent
        )
        return party_agent_out, enemy_agent_out, (resolved_overrides or None)

    def _run(self) -> None:
        if self.config.gateway:
            self._run_gateway()
        else:
            self._run_body()

    def _llm_seats(self) -> dict[str, str]:
        """The driver specs of this run that make model calls, keyed 'party', 'enemy' or a combatant id."""
        cfg = self.config
        seats: dict[str, str] = {}

        def _spec_if_llm(spec: Any) -> str | None:
            if is_llm_profile_id(spec):
                prof = cfg.llm_profiles.get(str(spec))
                return prof.driver_spec if prof is not None else str(spec)
            if is_llm_spec(spec):
                return str(spec)
            return None

        for key, spec in (("party", cfg.party_agent), ("enemy", cfg.enemy_agent)):
            resolved = _spec_if_llm(spec)
            if resolved is not None:
                seats[key] = resolved
        for raw in cfg.seat_overrides or []:
            cid, _, spec = str(raw).partition("=")
            resolved = _spec_if_llm(spec.strip())
            if resolved is not None:
                seats[cid.strip()] = resolved
        for cid, spec in (cfg.seat_agents or {}).items():
            resolved = _spec_if_llm(spec)
            if resolved is not None:
                seats[str(cid)] = resolved
        return seats

    def _run_gateway(self) -> None:
        """One run behind the playtest gateway (#181): an LLM run first gets a run pass from the broker, offline runs don't.

        The pass's bearer is only in this process's environment while its run plays. A paused run keeps its pass so
        Resume continues it. Any other end reports `/runs/<id>/end` to the broker.
        """
        cfg = self.config
        seats = self._llm_seats()
        # #217: a broker narrator makes paid calls too, so a run with only offline seats asks for a pass as well.
        broker_narrator = self.narrator if isinstance(self.narrator, BrokerNarrator) else None
        self._last_exc = None
        with self._cv:
            self.gateway_lock = None
        grant = self._gw_grant if self._resume_from is not None else None
        if self._gw_grant is not None and grant is None:
            self._end_gateway_run({"outcome": "abandoned"})
        if (seats or broker_narrator is not None) and grant is None:
            try:
                if self.broker is None:
                    raise BrokerError("No playtest broker is configured.")
                grant = self.broker.open_run("dungeon" if cfg.dungeon is not None else "encounter", seats)
            except (BrokerRefused, BrokerError) as exc:
                if not seats:
                    # Only the narrator wanted the pass: play the run with offline narration (fail closed, #217).
                    grant = None
                else:
                    self._refuse_gateway_run(exc)
                    return
            self._gw_grant = grant
        saved = (cfg.api_base, cfg.api_key_env)
        if grant is not None:
            os.environ[RUN_BEARER_ENV] = grant["run_bearer"]
            cfg.api_base, cfg.api_key_env = grant["base_url"], RUN_BEARER_ENV
            if broker_narrator is not None:
                broker_narrator.set_pass(grant["base_url"], grant["run_bearer"], grant.get("model"))
        try:
            self._run_body()
        finally:
            if broker_narrator is not None:
                self._await_narration(2 * broker_narrator.timeout_s + 2)
                broker_narrator.clear_pass()
            cfg.api_base, cfg.api_key_env = saved
            os.environ.pop(RUN_BEARER_ENV, None)
        self._end_gateway_pass(grant)

    def _await_narration(self, timeout_s: float) -> None:
        """Let queued narration beats use the pass before it ends (bounded; late beats fall back to offline)."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with self._cv:
                if self._narration_pending <= 0:
                    return
            time.sleep(0.05)

    def _refuse_gateway_run(self, exc: BrokerRefused | BrokerError) -> None:
        if isinstance(exc, BrokerRefused):
            with self._cv:
                self.gateway_lock = {"status": exc.status, "reason": exc.reason}
                self.status = "error"
                self.error = _GATEWAY_LOCK_TEXT.get(exc.reason, "The playtest gateway did not start this run.")
                self._cv.notify_all()
            return
        with self._cv:
            self.status = "error"
            self.error = str(exc)
            self._cv.notify_all()

    def _end_gateway_pass(self, grant: dict[str, Any] | None) -> None:
        if grant is None or self.status == "paused":
            return
        if self.status == "finished":
            body: dict[str, Any] = {"outcome": "finished"}
            if self.trace_written:
                body["trace_file"] = f"{grant['run_id']}.trace.json"
        else:
            reason = getattr(self._last_exc, "reason", None)
            body = {"outcome": "aborted", "reason": "cap_reached" if reason == "out_of_credits" else "error"}
            if reason == "out_of_credits":
                with self._cv:
                    self.error = "This run stopped: the AI budget for it ran out."
        self._end_gateway_run(body)

    def _surface_run_error(self, exc: BaseException) -> str:
        """Error text for /api/state: fixed phrases in gateway mode so raw exception text never flashes (#180)."""
        if self.config.gateway:
            if getattr(exc, "reason", None) == "out_of_credits" or isinstance(exc, MatchBudgetExceeded):
                return "This run stopped: the AI budget for it ran out."
            if isinstance(exc, ProviderUnavailable):
                return "This run stopped: the AI model service is unavailable."
        return scrub_secrets(str(exc) or type(exc).__name__)

    def _end_gateway_run(self, body: dict[str, Any]) -> None:
        grant, self._gw_grant = self._gw_grant, None
        if grant is not None and self.broker is not None:
            self.broker.end_run(grant["run_id"], body)

    def _run_body(self) -> None:
        cfg = self.config
        if cfg.dungeon is not None:
            self._run_dungeon()
            return
        resume = self._resume_from
        combatants: list[dict[str, Any]] = []
        try:
            source = load_session_checkpoint(resume)["scenario"] if resume is not None else cfg.scenario
            combatants = list(load_scenario(source, self.rules)["combatants"])
            self._set_party_entries(combatants)
        except Exception:  # the session reports a bad scenario itself
            self._set_party_entries([])
        while True:
            try:
                party_agent_run, enemy_agent_run, seat_overrides_run = self._resolve_runtime_drivers(
                    combatants,
                    seed=cfg.seed,
                )
                result = run_interactive_session(
                    None if resume is not None else cfg.scenario,
                    rules=self.rules,
                    play_as=cfg.play_as,
                    seat_overrides=seat_overrides_run,
                    party_agent=party_agent_run,
                    enemy_agent=enemy_agent_run,
                    human_driver=self._new_driver(),
                    output_fn=self._output,
                    seed=cfg.seed,
                    max_rounds=cfg.max_rounds,
                    max_actions_per_turn=cfg.max_actions_per_turn,
                    max_retries_per_action=cfg.max_retries_per_action,
                    human_reactions=cfg.human_reactions,
                    resume_path=resume,
                    api_base=cfg.api_base,
                    api_key_env=cfg.api_key_env,
                    temperature=cfg.temperature,
                    narrator=self._session_narrator(),
                    narrator_callback=self._record_narration,
                )
            except Exception as exc:  # surfaced to the browser, never a traceback
                self._last_exc = exc
                with self._cv:
                    self._seat_thinking = None
                    self.status = "error"
                    self.error = self._surface_run_error(exc)
                    self._cv.notify_all()
                return

            if result.get("status") == "paused":
                reason = str(result.get("reason") or "quit")
                saved = self._write_checkpoint(result["checkpoint"])
                if reason == "save" and saved and not self._abort:
                    self._output(f"[Checkpoint saved to {cfg.save_path}; play continues]")
                    resume = cfg.save_path
                    continue
                with self._cv:
                    self._seat_thinking = None
                    self.status = "paused"
                    self.pause_reason = reason
                    if saved:
                        self._resume_from = cfg.save_path
                    self._cv.notify_all()
                return

            trace_note = self._write_trace(result)
            with self._cv:
                self._seat_thinking = None
                self.transcript = result
                self.status = "finished"
                if trace_note:
                    self.notice = trace_note
                self._cv.notify_all()
            return

    def _wait_short_rest_choice(self, progress: dict[str, Any]) -> dict[str, Any]:
        with self._cv:
            self.dungeon_progress = copy.deepcopy(progress)
            self._pending_rest = None
            self.status = "short_rest"
            self._cv.notify_all()
            while self._pending_rest is None and not self._abort:
                self._cv.wait()
            if self._abort:
                self.status = "running"
                raise KeyboardInterrupt
            choice, self._pending_rest = self._pending_rest, None
            self.status = "running"
            return choice

    def _run_dungeon(self) -> None:
        cfg = self.config
        from srd2024.arena import dungeon as dungeon_mod

        try:
            compiled = dungeon_mod.load_dungeon(cfg.dungeon, self.rules)
            self._set_party_entries([{**p, "side": "party"} for p in compiled["party"]])
            party_carryover = dungeon_mod.init_party_carryover(compiled["party"], self.rules)
            rooms = list(compiled["rooms"])
            total_rooms = len(rooms)
            effective_allow_rest = bool(cfg.allow_short_rest) and bool(
                compiled.get("allow_short_rest_between_rooms", True)
            )
            room_traces: list[dict[str, Any]] = []
            rests: list[dict[str, Any]] = []
            rooms_cleared = 0
            last_winner = "enemy"
            persistent_party_drivers: dict[str, LLMSeatDriver] = {}

            self._output(
                f"=== Starting Dungeon: {compiled['name']} ({total_rooms} rooms, Tier {compiled['tier']}) ==="
            )

            for r_idx, room in enumerate(rooms):
                if not dungeon_mod._has_conscious_living_pc(party_carryover):
                    break

                with self._cv:
                    self.dungeon_progress = {
                        "room_index": r_idx,
                        "total_rooms": total_rooms,
                        "room_name": str(room.get("name") or f"Room {r_idx + 1}"),
                        "next_room_name": (
                            str(rooms[r_idx + 1].get("name") or f"Room {r_idx + 2}")
                            if r_idx + 1 < total_rooms
                            else None
                        ),
                        "party_summary": copy.deepcopy(party_carryover),
                    }

                self._output(f"\n--- Entering {room['name']} ({r_idx + 1}/{total_rooms}) ---")
                room_scenario = dungeon_mod.build_room_scenario(compiled, r_idx, party_carryover)
                room_seed = int(cfg.seed) + r_idx * 1000
                room_combatants = list(room_scenario.get("combatants") or [])
                party_agent_run, enemy_agent_run, seat_overrides_run = self._resolve_runtime_drivers(
                    room_combatants,
                    persistent_party=persistent_party_drivers,
                    seed=room_seed,
                )
                room_res = run_interactive_session(
                    room_scenario,
                    rules=self.rules,
                    play_as=cfg.play_as,
                    seat_overrides=seat_overrides_run,
                    party_agent=party_agent_run,
                    enemy_agent=enemy_agent_run,
                    human_driver=self._new_driver(),
                    output_fn=self._output,
                    seed=room_seed,
                    max_rounds=cfg.max_rounds,
                    max_actions_per_turn=cfg.max_actions_per_turn,
                    max_retries_per_action=cfg.max_retries_per_action,
                    human_reactions=cfg.human_reactions,
                    api_base=cfg.api_base,
                    api_key_env=cfg.api_key_env,
                    temperature=cfg.temperature,
                    narrator=self._session_narrator(),
                    narrator_callback=self._record_narration,
                    room_index=r_idx,
                    emit_finish=False,
                )
                if room_res.get("status") == "paused":
                    with self._cv:
                        self._seat_thinking = None
                        self.status = "paused"
                        self.pause_reason = str(room_res.get("reason") or "quit")
                        self._cv.notify_all()
                    return

                room_traces.append(room_res)
                last_winner = str(room_res.get("winner") or "draw")
                room_won = last_winner == "party"
                party_carryover = dungeon_mod.extract_party_carryover(
                    room_res["final_state"],
                    party_carryover,
                    room_won=room_won,
                )
                room_hooks: list[str] = []
                for act in room_res.get("actions") or []:
                    if isinstance(act, dict):
                        room_hooks.extend(str(h) for h in (act.get("narrative_hooks") or []) if str(h).strip())
                enemy_names = [
                    str(c.get("name") or "")
                    for c in (room_res.get("final_state") or {}).get("combatants", {}).values()
                    if isinstance(c, dict) and c.get("side") == "enemy" and c.get("name")
                ]
                room_name_str = str(room.get("name") or f"Room {r_idx + 1}")
                for pc_id, drv in persistent_party_drivers.items():
                    drv.memory.record_room_summary(
                        room_name=room_name_str,
                        winner=last_winner,
                        rounds=int(room_res.get("rounds") or 1),
                        actor_id=pc_id,
                        party_carryover=party_carryover,
                        enemy_names=enemy_names,
                        hooks=room_hooks,
                    )
                if not room_won:
                    break

                rooms_cleared += 1
                if r_idx + 1 < total_rooms:
                    if not dungeon_mod._has_any_living_pc(party_carryover):
                        break
                    next_room = rooms[r_idx + 1]
                    if effective_allow_rest:
                        choice = self._wait_short_rest_choice(
                            {
                                "room_index": r_idx,
                                "total_rooms": total_rooms,
                                "room_name": str(room.get("name") or f"Room {r_idx + 1}"),
                                "next_room_name": str(next_room.get("name") or f"Room {r_idx + 2}"),
                                "party_summary": party_carryover,
                            }
                        )
                        if choice.get("take_rest", True):
                            rest_rng = dungeon_mod.DeterministicRNG(seed=(int(cfg.seed) ^ 0x52455354) + r_idx)
                            party_carryover, rest_rec = dungeon_mod.resolve_short_rest(
                                party_carryover,
                                rng=rest_rng,
                                plan=choice.get("plan"),
                            )
                            rest_entry = {
                                "after_room_index": r_idx,
                                "after_room_id": str(room.get("id") or f"room-{r_idx + 1}"),
                                **rest_rec,
                            }
                        else:
                            rest_entry = {
                                "after_room_index": r_idx,
                                "after_room_id": str(room.get("id") or f"room-{r_idx + 1}"),
                                "taken": False,
                                "per_pc": {},
                            }
                    else:
                        rest_entry = {
                            "after_room_index": r_idx,
                            "after_room_id": str(room.get("id") or f"room-{r_idx + 1}"),
                            "taken": False,
                            "per_pc": {},
                        }
                    rests.append(rest_entry)
                    for pc_id, drv in persistent_party_drivers.items():
                        drv.memory.record_short_rest(
                            after_room_name=room_name_str,
                            rest_record=rest_entry,
                            actor_id=pc_id,
                        )
                    with self._cv:
                        self._last_rest_record = copy.deepcopy(rest_entry)
                    viewer_side = "enemy" if str(cfg.play_as or "").strip().lower() == "dm" else "party"
                    self._narrate_dungeon_beat(
                        "rest",
                        "narrate_short_rest",
                        rest_entry,
                        {
                            "dungeon_name": str(compiled.get("name") or ""),
                            "room_name": str(room.get("name") or f"Room {r_idx + 1}"),
                            "next_room_name": str(next_room.get("name") or f"Room {r_idx + 2}"),
                            "room_index": r_idx,
                            "total_rooms": total_rooms,
                            "pc_names": {str(pc["id"]): str(pc["name"]) for pc in compiled["party"]},
                            "viewer_side": viewer_side,
                        },
                        round_num=None,
                        room_index=r_idx,
                    )
                    if not dungeon_mod._has_conscious_living_pc(party_carryover):
                        break

            winner = "party" if rooms_cleared == total_rooms else last_winner
            final_party_state = dungeon_mod._format_final_party_state(party_carryover)
            party_driver_cfg, enemy_driver_cfg, seats_cfg = dungeon_mod.build_dungeon_seat_controllers(
                compiled,
                room_traces,
                fallback_party=cfg.party_agent,
                fallback_enemy=cfg.enemy_agent,
            )
            result: dict[str, Any] = {
                "schema_version": dungeon_mod.DUNGEON_SCHEMA_VERSION,
                "kind": "dungeon_trace",
                "dataset_id": self.rules.dataset_id,
                "dungeon": {
                    "id": compiled["id"],
                    "name": compiled["name"],
                    "tier": int(compiled["tier"]),
                    "party_level": int(compiled["party_level"]),
                    "total_rooms": total_rooms,
                },
                "config": {
                    "seed": int(cfg.seed),
                    "party_driver": party_driver_cfg,
                    "enemy_driver": enemy_driver_cfg,
                    "seats": seats_cfg,
                    "allow_short_rest": effective_allow_rest,
                    "human_reactions": str(cfg.human_reactions),
                    "max_actions_per_turn": int(cfg.max_actions_per_turn),
                    "max_retries_per_action": int(cfg.max_retries_per_action),
                },
                "winner": winner,
                "rooms_cleared": rooms_cleared,
                "total_rooms": total_rooms,
                "rooms": room_traces,
                "rests": rests,
                "final_party_state": final_party_state,
            }
            dungeon_mod.scrub_dungeon_trace(result)
            result["scorecard"] = dungeon_mod.score_dungeon(result, self.rules)
            result["digest"] = dungeon_mod.compute_dungeon_digest(result)
            viewer_side = "enemy" if str(cfg.play_as or "").strip().lower() == "dm" else "party"
            total_rounds = sum(int(r.get("rounds") or 0) for r in room_traces)
            survivor_names = [
                str(co["name"])
                for co in party_carryover.values()
                if bool(co.get("alive", False)) and int(co.get("hp", 0)) > 0
            ]
            fallen_names = [
                str(co["name"])
                for co in party_carryover.values()
                if not (bool(co.get("alive", False)) and int(co.get("hp", 0)) > 0)
            ]
            last_room_idx = max(0, len(room_traces) - 1) if room_traces else 0
            self._narrate_dungeon_beat(
                "finish",
                "narrate_finish",
                {
                    "winner": winner,
                    "rounds": total_rounds,
                    "rooms_cleared": rooms_cleared,
                    "total_rooms": total_rooms,
                    "kind": "dungeon_trace",
                    "party_alive": len(survivor_names),
                    "party_total": len(party_carryover),
                    "survivor_names": survivor_names,
                    "fallen_names": fallen_names,
                },
                {
                    "scenario_name": str(compiled.get("name") or ""),
                    "dungeon_name": str(compiled.get("name") or ""),
                    "room_index": last_room_idx,
                    "total_rooms": total_rooms,
                    "viewer_side": viewer_side,
                },
                round_num=total_rounds,
                room_index=last_room_idx,
            )
        except KeyboardInterrupt:
            with self._cv:
                self._seat_thinking = None
                self.status = "paused"
                self.pause_reason = "quit"
                self._cv.notify_all()
            return
        except Exception as exc:
            self._last_exc = exc
            with self._cv:
                self._seat_thinking = None
                self.status = "error"
                self.error = self._surface_run_error(exc)
                self._cv.notify_all()
            return

        trace_note = self._write_trace(result)
        with self._cv:
            self._seat_thinking = None
            self.transcript = result
            self.dungeon_progress = None
            self.status = "finished"
            if trace_note:
                self.notice = trace_note
            self._cv.notify_all()

    def _write_checkpoint(self, payload: dict[str, Any]) -> bool:
        path = self.config.save_path
        if path is None:
            self._output("[Session paused: no --save path was given at launch, so no checkpoint was written]")
            return False
        try:
            # Overwrite rule as the CLI: refuse an existing file unless --force, except
            # one this server wrote itself earlier in the same launch.
            save_session_checkpoint(path, payload, force=self.config.force or self.checkpoint_written)
        except (OSError, ValueError) as exc:
            with self._cv:
                self.notice = scrub_secrets(f"Checkpoint not saved: {exc}")
            self._output(f"[Checkpoint not saved: {exc}]")
            return False
        with self._cv:
            self.checkpoint_written = True
        self._output(f"[Session paused — checkpoint saved to {path}]")
        return True

    def _display_trace_path(self, path: Path) -> str:
        try:
            rel = path.resolve().relative_to(REPO_ROOT.resolve())
            return rel.as_posix()
        except ValueError:
            return path.name

    def _next_auto_trace_path(self, transcript: dict[str, Any]) -> Path:
        env_dir = os.environ.get("SRD_AUTO_TRACE_DIR", "").strip()
        base_dir = self.config.auto_trace_dir or (Path(env_dir) if env_dir else DEFAULT_AUTO_TRACE_DIR)
        dg = transcript.get("dungeon") or {}
        raw_id = str(dg.get("id") or self._scenario_id or "dungeon")
        safe_id = re.sub(r"[^A-Za-z0-9._-]", "-", raw_id).strip("-") or "dungeon"
        seed = int((transcript.get("config") or {}).get("seed", self.config.seed))
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        stem = f"{stamp}-{safe_id}-seed{seed}"
        candidate = base_dir / f"{stem}.trace.json"
        suffix = 2
        while candidate.exists():
            candidate = base_dir / f"{stem}-{suffix}.trace.json"
            suffix += 1
        return candidate

    def _gateway_trace_path(self) -> Path:
        """`<trace-dir>/<run_id>.trace.json` for a broker run, else the next free `offline-<n>.trace.json`."""
        base = self.config.trace_dir
        assert base is not None
        grant = self._gw_grant
        if grant is not None and RUN_ID_RE.fullmatch(str(grant.get("run_id"))):
            return base / f"{grant['run_id']}.trace.json"
        while True:
            self._offline_runs += 1
            candidate = base / f"offline-{self._offline_runs}.trace.json"
            if not candidate.exists():
                return candidate

    def _write_trace(self, transcript: dict[str, Any]) -> str | None:
        if self.config.gateway and self.config.trace_dir is not None:
            if transcript.get("kind") == "dungeon_trace":
                from srd2024.arena import dungeon as dungeon_mod

                dungeon_mod.scrub_dungeon_trace(transcript)
            path = self._gateway_trace_path()
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(transcript, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            except OSError:
                return "Trace not written. Use Export to download it."
            self.trace_written = True
            self.trace_autosaved = True
            self.trace_path = path.name
            return None
        path = self.config.out_trace
        autosave = False
        if path is None:
            if transcript.get("kind") != "dungeon_trace":
                return None
            from srd2024.arena import dungeon as dungeon_mod

            dungeon_mod.scrub_dungeon_trace(transcript)
            path = self._next_auto_trace_path(transcript)
            autosave = True
        try:
            if not autosave and path.exists() and not (self.config.force or self._trace_owned_by_launch):
                raise FileExistsError(f"Refusing to overwrite '{path}'. Pass --force to replace it.")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(transcript, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            return f"Trace not written: {exc}. Use Export to download it."
        self.trace_written = True
        self.trace_autosaved = autosave
        self.trace_path = scrub_secrets(self._display_trace_path(path))
        if not autosave:
            self._trace_owned_by_launch = True
            self._output(f"[Trace written to {path}]")
        else:
            self._output(f"[Trace auto-saved to {self.trace_path}]")
        return None

    def _write_build(self, spec: dict[str, Any]) -> str | None:
        path = self.config.save_build
        if path is None:
            return None
        try:
            if path.exists() and not (self.config.force or self._build_owned_by_launch):
                raise FileExistsError(f"Refusing to overwrite '{path}'. Pass --force to replace it.")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            return f"Build not written: {exc}. Use Export JSON to download it."
        self.build_written = True
        self._build_owned_by_launch = True
        self._output(f"[Build written to {path}]")
        return None

    # ---- request-thread API --------------------------------------------------

    def start(self, wait_s: float = DEFAULT_WAIT_S) -> dict[str, Any]:
        with self._cv:
            if self.status == "paused" and self._resume_from is not None and self.checkpoint_written:
                pass
            elif self.status != "ready":
                raise ApiError(409, f"The session is {self.status}; it can't be started again.")
            mark = self._log_seq
            narration_mark = self._narration_seq
            self.status = "running"
            self.pause_reason = None
            self.notice = None
            self._thread = threading.Thread(target=self._run, name="srd-web-session", daemon=True)
            self._thread.start()
            self._wait_quiet(wait_s)
            return self.snapshot(since=mark, narration_since=narration_mark)

    def restart(self, wait_s: float = DEFAULT_WAIT_S) -> dict[str, Any]:
        """Start a fresh run of the current scenario or dungeon after finish/pause/error."""
        with self._cv:
            if self.status not in ("finished", "paused", "error"):
                raise ApiError(409, f"The session is {self.status}; finish or quit before playing again.")
            if self.config.scenario is None and self.config.dungeon is None and self.config.resume_path is None:
                raise ApiError(409, "No scenario or dungeon is configured to play again.")
            prev_thread = self._thread
        if prev_thread is not None and prev_thread.is_alive():
            prev_thread.join(timeout=2.0)
        with self._cv:
            if self.status not in ("finished", "paused", "error"):
                raise ApiError(409, f"The session is {self.status}; finish or quit before playing again.")
            self._resume_from = (
                None
                if (self.config.scenario is not None or self.config.dungeon is not None)
                else self.config.resume_path
            )
            self._abort = False
            self._pending = None
            self._pending_rest = None
            self._last_rest_record = None
            self.dungeon_progress = None
            self.transcript = None
            self.error = None
            self.notice = None
            self.pause_reason = None
            self.trace_written = False
            self.trace_autosaved = False
            self.trace_path = None
            self.checkpoint_written = False
            self._view = None
            self._menu = []
            self._clear_seat_activity()
            self._reset_narration_epoch()
            mark = self._log_seq
            narration_mark = self._narration_seq
            self.status = "running"
            self._thread = threading.Thread(target=self._run, name="srd-web-session", daemon=True)
            self._thread.start()
            self._wait_quiet(wait_s)
            return self.snapshot(since=mark, narration_since=narration_mark)

    def _wait_quiet(self, wait_s: float) -> None:
        deadline = time.monotonic() + max(0.0, wait_s)
        while self.status == "running":
            left = deadline - time.monotonic()
            if left <= 0:
                break
            self._cv.wait(left)

    def submit(self, line: str, *, decision: int | None, wait_s: float = DEFAULT_WAIT_S) -> tuple[dict[str, Any], str | None]:
        """Send one terminal-equivalent line and wait until the table is quiet again."""
        with self._cv:
            if self.status != "awaiting_input":
                raise ApiError(409, f"Not waiting for your input (session is {self.status}).")
            if decision is not None and decision != self._decision_id:
                raise ApiError(409, "That menu is out of date. Refresh and choose again.", decision=self._decision_id)
            mark = self._log_seq
            narration_mark = self._narration_seq
            rej_mark = len(self._rejections)
            self._pending = line
            self.status = "running"
            self._cv.notify_all()
            self._wait_quiet(wait_s)
            error = None
            for _, reason in self._rejections[rej_mark:]:
                error = reason
            for entry in self._log:
                if entry["seq"] > mark and entry["text"].strip().startswith(_REJECTED_PREFIX):
                    error = entry["text"].strip()[len(_REJECTED_PREFIX):].strip()
            return self.snapshot(since=mark, narration_since=narration_mark), error

    def launch_custom(
        self,
        launch_spec: dict[str, Any],
        wait_s: float = DEFAULT_WAIT_S,
        *,
        builder_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Start a custom single encounter or 3-room dungeon from the builder lobby."""
        mode = launch_spec["mode"]
        if mode == "dungeon":
            try:
                from srd2024.arena import dungeon as _dungeon_mod  # noqa: F401
            except ImportError as exc:
                raise ApiError(
                    501,
                    "Multi-room dungeon engine (srd2024.arena.dungeon) is not available yet.",
                ) from exc
        with self._cv:
            if self.status in ("running", "awaiting_input", "short_rest"):
                raise ApiError(409, f"A session is already active ({self.status}); finish or quit it first.")
            prev_thread = self._thread
        if prev_thread is not None and prev_thread.is_alive():
            prev_thread.join(timeout=2.0)
        with self._cv:
            if self.status in ("running", "awaiting_input", "short_rest"):
                raise ApiError(409, f"A session is already active ({self.status}); finish or quit it first.")
            self.config.builder_mode = False
            self.config.play_as = launch_spec["play_as"]
            self.config.seat_overrides = None
            self.config.party_agent = launch_spec["party_agent"]
            self.config.enemy_agent = launch_spec["enemy_agent"]
            self.config.seat_agents = dict(launch_spec.get("seat_agents") or {})
            self.config.seat_personas = copy.deepcopy(launch_spec.get("seat_personas") or {})
            self.config.seed = int(launch_spec["seed"])
            self.config.allow_short_rest = bool(launch_spec.get("allow_short_rest", True))
            self.config.human_reactions = str(launch_spec.get("human_reactions", "manual"))
            if mode == "dungeon":
                compiled_spec = copy.deepcopy(launch_spec["dungeon"])
                self.config.dungeon = launch_spec["dungeon"]
                self.config.scenario = None
                self._scenario_name = str(launch_spec["dungeon"]["name"])
                self._scenario_id = str(launch_spec["dungeon"]["id"])
            else:
                compiled_spec = copy.deepcopy(launch_spec["scenario"])
                self.config.scenario = launch_spec["scenario"]
                self.config.dungeon = None
                self._scenario_name = str(launch_spec["scenario"]["name"])
                self._scenario_id = str(launch_spec["scenario"]["id"])
            self._last_compiled_build = {"mode": mode, "spec": compiled_spec}
            if builder_payload is not None:
                self._last_builder_payload = copy.deepcopy(builder_payload)
            self._resume_from = None
            self._abort = False
            self._pending = None
            self._pending_rest = None
            self._last_rest_record = None
            self.dungeon_progress = None
            self.transcript = None
            self.trace_written = False
            self.trace_autosaved = False
            self.trace_path = None
            self.error = None
            self.notice = None
            self.pause_reason = None
            self.checkpoint_written = False
            self._view = None
            self._menu = []
            self._clear_seat_activity()
            self._reset_narration_epoch()
            mark = self._log_seq
            narration_mark = self._narration_seq
            build_notice = self._write_build(compiled_spec)
            if build_notice:
                self.notice = build_notice
            self.status = "running"
            self._thread = threading.Thread(target=self._run, name="srd-web-session", daemon=True)
            self._thread.start()
            self._wait_quiet(wait_s)
            return self.snapshot(since=mark, narration_since=narration_mark)

    def edit_builder(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """Return to the Custom Builder lobby pre-populated with the last launched payload."""
        with self._cv:
            if self.status not in ("finished", "paused", "error"):
                raise ApiError(409, f"The session is {self.status}; finish or quit before returning to the Builder.")
            if self._last_builder_payload is None:
                raise ApiError(409, "No custom Builder payload is stored for this session.")
            prev_thread = self._thread
        if prev_thread is not None and prev_thread.is_alive():
            prev_thread.join(timeout=2.0)
        with self._cv:
            if self.status not in ("finished", "paused", "error"):
                raise ApiError(409, f"The session is {self.status}; finish or quit before returning to the Builder.")
            if self._last_builder_payload is None:
                raise ApiError(409, "No custom Builder payload is stored for this session.")
            draft = normalize_builder_payload(
                self._last_builder_payload,
                self.rules,
                llm_profiles=self.config.llm_profiles,
            )
            self.config.builder_mode = True
            self._scenario_name = "Custom Builder"
            self._scenario_id = "builder"
            self._resume_from = None
            self._abort = False
            self._pending = None
            self._pending_rest = None
            self._last_rest_record = None
            self.dungeon_progress = None
            self.transcript = None
            self.error = None
            self.notice = None
            self.pause_reason = None
            self.trace_written = False
            self.trace_autosaved = False
            self.trace_path = None
            self.checkpoint_written = False
            self._view = None
            self._menu = []
            self._party_entries = {}
            self._clear_seat_activity()
            self._reset_narration_epoch()
            mark = self._log_seq
            narration_mark = self._narration_seq
            self.status = "builder"
            return self.snapshot(since=mark, narration_since=narration_mark), draft

    def builder_draft(self) -> dict[str, Any] | None:
        with self._cv:
            payload = copy.deepcopy(self._last_builder_payload)
        if payload is None:
            return None
        return normalize_builder_payload(payload, self.rules, llm_profiles=self.config.llm_profiles)

    def export_build(self) -> tuple[str, dict[str, Any]]:
        """Return `(mode, spec_dict)` for the most recently launched custom build."""
        with self._cv:
            saved = copy.deepcopy(self._last_compiled_build)
        if saved is None:
            raise ApiError(409, "No custom build has been launched yet; use POST /api/builder/export with a draft payload.")
        return str(saved["mode"]), saved["spec"]

    def submit_short_rest(
        self,
        *,
        take_rest: bool,
        plan: dict[str, Any] | None,
        wait_s: float = DEFAULT_WAIT_S,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Resolve an inter-room Short Rest in dungeon play."""
        with self._cv:
            if self.status != "short_rest":
                raise ApiError(409, f"Not waiting for a Short Rest (session is {self.status}).")
            mark = self._log_seq
            narration_mark = self._narration_seq
            self._last_rest_record = None
            self._pending_rest = {"take_rest": bool(take_rest), "plan": copy.deepcopy(plan) if plan is not None else None}
            self.status = "running"
            self._cv.notify_all()
            self._wait_quiet(wait_s)
            return self.snapshot(since=mark, narration_since=narration_mark), copy.deepcopy(self._last_rest_record)

    def current_menu(self) -> tuple[int, list[dict[str, Any]], dict[str, Any] | None]:
        with self._cv:
            if self.status != "awaiting_input":
                raise ApiError(409, f"Not waiting for your input (session is {self.status}).")
            return self._decision_id, copy.deepcopy(self._menu), copy.deepcopy(self._view)

    def snapshot(self, *, since: int = 0, narration_since: int = 0) -> dict[str, Any]:
        with self._cv:
            lines = [e for e in self._log if e["seq"] > since][:MAX_LOG_PER_RESPONSE]
            narration_entries = [e for e in self._narration if e["seq"] > narration_since][:MAX_NARRATION_PER_RESPONSE]
            result = None
            if self.transcript is not None:
                sc = self.transcript.get("scorecard") or {}
                if self.transcript.get("kind") == "dungeon_trace":
                    rooms_list = self.transcript.get("rooms") or []
                    result = {
                        "winner": self.transcript.get("winner"),
                        "rounds": sum(int(r.get("rounds") or 0) for r in rooms_list),
                        "actions": sum(len(r.get("actions") or []) for r in rooms_list),
                        "rooms_cleared": self.transcript.get("rooms_cleared"),
                        "total_rooms": self.transcript.get("total_rooms"),
                        "composite_score": sc.get("composite_score"),
                        "digest": self.transcript.get("digest"),
                    }
                else:
                    result = {
                        "winner": self.transcript.get("winner"),
                        "rounds": self.transcript.get("rounds"),
                        "actions": len(self.transcript.get("actions") or []),
                        "composite_score": sc.get("composite_score"),
                        "digest": self.transcript.get("digest"),
                    }
            live = self.status == "awaiting_input"
            return {
                "status": self.status,
                "scenario": {"id": self._scenario_id, "name": self._scenario_name},
                "seat": self.config.play_as,
                "human_reactions": self.config.human_reactions,
                "features": {
                    "nl": self.nl_driver is not None,
                    "save": self.config.save_path is not None,
                    "out_trace": self.config.out_trace is not None,
                    "save_build": self.config.save_build is not None,
                    "resume": self.status == "paused" and self.checkpoint_written,
                    "restart": self.status in ("finished", "paused", "error")
                    and (
                        self.config.scenario is not None
                        or self.config.dungeon is not None
                        or self.config.resume_path is not None
                    ),
                    "edit_builder": self.status in ("finished", "paused", "error")
                    and self._last_builder_payload is not None,
                    "narrator": self.narrator is not None,
                },
                "dm_style": self.config.dm_style if self.narrator is not None else None,
                "narration": copy.deepcopy(narration_entries),
                "narration_next": narration_entries[-1]["seq"] if narration_entries else narration_since,
                "narration_pending": bool(self._narration_pending > 0),
                "decision": self._decision_id if live else None,
                "view": copy.deepcopy(self._view),
                "menu": copy.deepcopy(self._menu) if live else [],
                "dungeon_progress": copy.deepcopy(self.dungeon_progress),
                "party_info": (
                    {cid: party_class_info(e["statblock"]) for cid, e in self._party_entries.items()}
                    if self._party_viewer()
                    else {}
                ),
                "log": lines,
                "log_next": lines[-1]["seq"] if lines else since,
                "result": result,
                "trace_written": self.trace_written,
                "trace_autosaved": self.trace_autosaved,
                "trace_path": self.trace_path,
                "build_written": self.build_written,
                "checkpoint_written": self.checkpoint_written,
                "pause_reason": self.pause_reason,
                "seat_activity": {
                    "thinking": copy.deepcopy(self._seat_thinking),
                    "fallbacks": copy.deepcopy(list(self._seat_fallbacks.values())),
                },
                "notice": self.notice,
                "error": self.error,
                # Gateway mode (#181): the page shows the feedback panel and the run lock from this.
                "gateway": {"lock": copy.deepcopy(self.gateway_lock)} if self.config.gateway else None,
            }

    def trace(self) -> dict[str, Any]:
        with self._cv:
            if self.transcript is None:
                raise ApiError(409, "The match is not finished yet, so there is no trace.")
            return self.transcript

    def shutdown(self, timeout: float = 5.0) -> None:
        with self._cv:
            self._abort = True
            self._reset_narration_epoch()
            self._cv.notify_all()
            thread = self._thread
            narrator_thread = self._narrator_thread
        if thread is not None:
            thread.join(timeout)
        if narrator_thread is not None:
            try:
                self._narrator_queue.put_nowait(None)
            except queue.Full:
                self._drain_narration_queue()
                try:
                    self._narrator_queue.put_nowait(None)
                except queue.Full:
                    pass
            narrator_thread.join(min(2.0, timeout))


# ---- action validation ---------------------------------------------------------


def _menu_index_for(menu: list[dict[str, Any]], want: dict[str, Any]) -> int:
    """Return the one menu index whose intent matches every field in `want`."""
    matches = [m for m in menu if all(m["intent"].get(k) == v for k, v in want.items())]
    if not matches:
        raise ApiError(422, f"No legal menu action matches that {want.get('type', 'intent')}.")
    if len(matches) > 1:
        raise ApiError(422, f"{len(matches)} legal actions match; add fields to pick one (or send its menu index).")
    return int(matches[0]["index"])


def action_to_line(body: dict[str, Any], menu: list[dict[str, Any]], view: dict[str, Any] | None) -> str:
    """Validate one browser action against the legal menu and return the terminal line for it."""
    kind = body.get("kind")
    if not isinstance(kind, str):
        raise ApiError(400, "'kind' must be a string.")
    allowed = {"kind", "decision"}
    actor_id = str(((view or {}).get("self") or {}).get("id") or "")

    def _only(*keys: str) -> None:
        extra = set(body) - allowed - set(keys)
        if extra:
            raise ApiError(400, f"Unknown field(s) for '{kind}': {', '.join(sorted(extra))}.")

    if kind == "menu":
        _only("index")
        idx = body.get("index")
        if not _is_int(idx) or not 1 <= idx <= len(menu):
            raise ApiError(422, f"'index' must be a menu number from 1 to {len(menu)}.")
        return str(idx)
    if kind == "move":
        _only("x", "y")
        x, y = body.get("x"), body.get("y")
        if not (_is_int(x) and _is_int(y)):
            raise ApiError(400, "'x' and 'y' must be integers (feet).")
        if x % 5 or y % 5 or abs(x) > MAX_COORD_FT or abs(y) > MAX_COORD_FT:
            raise ApiError(422, "Move to a 5-ft grid square: x and y must be multiples of 5 within the board.")
        return f"move {x} {y}"
    if kind == "stand":
        _only()
        if not any(m["intent"].get("type") == "move" and m["intent"].get("stand_up") for m in menu):
            raise ApiError(422, "Standing up is not on the legal action menu right now.")
        return "stand"
    if kind == "reroll":
        _only()
        if not any(m["intent"].get("type") == "reroll" for m in menu):
            raise ApiError(422, "There is no roll to reroll with Heroic Inspiration right now.")
        return "r"
    if kind == "end_turn":
        _only()
        return "e"
    if kind == "say":
        _only("text")
        return f"say {_clean_text(body.get('text'), label='text')}"
    if kind == "intent" or kind in _STRUCTURED_KINDS:
        if kind == "intent":
            _only("intent")
            want = body.get("intent")
            if not isinstance(want, dict) or not isinstance(want.get("type"), str):
                raise ApiError(400, "'intent' must be an object with a string 'type'.")
            want = dict(want)
        else:
            _only(
                "target_id", "target_ids", "weapon", "spell", "slot_level", "action", "ally_id", "offhand",
                "feature", "mode", "amount", "allocations", "move_to", "source",
            )
            want = {k: v for k, v in body.items() if k not in allowed}
            want["type"] = kind
        unknown = set(want) - _INTENT_KEYS
        if unknown:
            raise ApiError(400, f"Unknown intent field(s): {', '.join(sorted(unknown))}.")
        if want.get("actor_id", actor_id) != actor_id:
            raise ApiError(422, "You can only act for the active combatant.")
        want.setdefault("actor_id", actor_id)
        if want["type"] in ("end_turn", "reroll") and set(want) <= {"type", "actor_id"}:
            return "e" if want["type"] == "end_turn" else action_to_line({"kind": "reroll"}, menu, view)
        if want["type"] == "move" and set(want) <= {"type", "actor_id", "to"} and isinstance(want.get("to"), dict):
            to = want["to"]
            if set(to) != {"x", "y"}:
                raise ApiError(400, "'to' must be {x, y}.")
            return action_to_line({"kind": "move", "x": to.get("x"), "y": to.get("y")}, menu, view)
        return str(_menu_index_for(menu, want))
    raise ApiError(400, f"Unknown action kind '{kind}'.")


def nl_to_line(body: dict[str, Any]) -> str:
    extra = set(body) - {"text", "decision"}
    if extra:
        raise ApiError(400, f"Unknown field(s): {', '.join(sorted(extra))}.")
    text = _clean_text(body.get("text"), label="text")
    if _COMMAND_RE.match(text):
        raise ApiError(422, "That looks like a terminal command. Use the action buttons for menu choices, moves, say, save and quit.")
    return text


# ---- HTTP ----------------------------------------------------------------------


def load_static_files(web_root: Path = WEB_ROOT) -> dict[str, tuple[bytes, str]]:
    out: dict[str, tuple[bytes, str]] = {}
    for url_path, rel in STATIC_FILES.items():
        path = web_root / rel
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError(f"srd-web static file missing: web/{rel}")
        out[url_path] = (path.read_bytes(), _MIME[path.suffix])
    return out


class TabletopServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(
        self,
        session: TabletopSession,
        *,
        host: str = BIND_HOST,
        port: int = 0,
        token: str | None = None,
        public_origin: str | None = None,
    ) -> None:
        if host != BIND_HOST:
            raise ValueError(f"srd-web only binds {BIND_HOST}; refusing host {host!r}.")
        self.gateway = public_origin is not None
        if self.gateway and (token is None or not _GATEWAY_TOKEN_RE.fullmatch(token)):
            raise ValueError("Gateway mode needs a gateway-issued token of 32+ URL-safe characters.")
        self.session = session
        self.token = token or secrets.token_urlsafe(32)
        self.static = load_static_files()
        super().__init__((BIND_HOST, int(port)), _Handler)
        if self.server_address[0] != BIND_HOST:  # pragma: no cover - defensive
            raise RuntimeError("srd-web bound to an unexpected address.")
        bound = int(self.server_address[1])
        self.port = bound
        self.allowed_hosts = {f"127.0.0.1:{bound}", f"localhost:{bound}"}
        self.allowed_origins = {f"http://{h}" for h in self.allowed_hosts}
        if public_origin is not None:
            origin, public_host = normalize_public_origin(public_origin)
            self.allowed_hosts.add(public_host)
            self.allowed_origins.add(origin)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/#token={self.token}"


class _Handler(BaseHTTPRequestHandler):
    server: TabletopServer
    server_version = "srd-web"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        # Quiet by default: the token never appears in a request line, but keep logs empty anyway.
        return

    # ---- responses

    def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: Any, extra: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra)

    def _error(self, err: ApiError) -> None:
        extra = {"WWW-Authenticate": "Bearer"} if err.status == 401 else None
        self._json(err.status, {"error": err.message, **err.extra}, extra)

    # ---- checks

    def _check_origin(self, *, require: bool) -> None:
        host = self.headers.get("Host", "")
        if self.server.gateway:
            host = host.lower()  # DNS names are case-insensitive; the gateway's public host may arrive in any case
        if host not in self.server.allowed_hosts:
            raise ApiError(403, "Host not allowed.")
        origin = self.headers.get("Origin")
        if origin is None:
            if require:
                raise ApiError(403, "Origin header required.")
        elif origin not in self.server.allowed_origins:
            raise ApiError(403, "Origin not allowed.")
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None and site not in ("same-origin", "none"):
            raise ApiError(403, "Cross-site request refused.")

    def _check_token(self) -> None:
        auth = self.headers.get("Authorization")
        if not auth:
            raise ApiError(401, "Missing bearer token.")
        scheme, _, value = auth.partition(" ")
        if scheme.lower() != "bearer" or not value or not hmac.compare_digest(value.strip().encode(), self.server.token.encode()):
            raise ApiError(403, "Invalid token.")

    def _read_json(self, max_bytes: int = MAX_BODY_BYTES) -> dict[str, Any]:
        ctype = self.headers.get("Content-Type", "")
        if ctype.split(";", 1)[0].strip().lower() != "application/json":
            raise ApiError(415, "Content-Type must be application/json.")
        if self.headers.get("Transfer-Encoding"):
            raise ApiError(411, "Chunked bodies are not accepted; send Content-Length.")
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or not raw_len.isdigit():
            raise ApiError(411, "Content-Length required.")
        length = int(raw_len)
        if length > max_bytes:
            self.close_connection = True
            raise ApiError(413, f"Body larger than {max_bytes} bytes.")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            raise ApiError(400, "Body is not valid JSON or exceeds nesting depth limit.") from None
        if not isinstance(data, dict):
            raise ApiError(400, "Body must be a JSON object.")
        try:
            check_json_depth(data)
        except KeyError as exc:
            raise ApiError(400, exc.args[0] if exc.args else "JSON nesting depth exceeds limit.") from None
        return data

    # ---- routing

    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        self._dispatch("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._dispatch("OPTIONS")

    def _dispatch(self, method: str) -> None:
        try:
            parts = urlsplit(self.path)
            path = parts.path
            if self.server.gateway and path == "/healthz" and method in ("GET", "HEAD"):
                # The gateway's readiness probe needs no token and returns no data.
                self._check_origin(require=False)
                self._json(200, {"ok": True})
                return
            if method in ("GET", "HEAD") and not path.startswith("/api/"):
                self._check_origin(require=False)
                if path not in self.server.static:
                    raise ApiError(404, "Not found.")
                body, ctype = self.server.static[path]
                self._send(200, body, ctype)
                return
            if not path.startswith("/api/"):
                raise ApiError(405, "Method not allowed.")
            self._check_origin(require=method == "POST")
            self._check_token()
            self._api(method, path, parse_qs(parts.query))
        except ApiError as err:
            self._error(err)
        except Exception as exc:  # pragma: no cover - last-resort guard, no traceback to the client
            self._json(500, {"error": scrub_secrets(f"Internal error: {type(exc).__name__}")})

    def _api(self, method: str, path: str, query: dict[str, list[str]]) -> None:
        session = self.server.session
        if method == "GET" and path == "/api/state":
            since = 0
            if "since" in query:
                raw = query["since"][0]
                if not raw.isdigit():
                    raise ApiError(400, "'since' must be a non-negative integer.")
                since = int(raw)
            narration_since = 0
            if "narration_since" in query:
                raw_n = query["narration_since"][0]
                if not raw_n.isdigit():
                    raise ApiError(400, "'narration_since' must be a non-negative integer.")
                narration_since = int(raw_n)
            self._json(200, session.snapshot(since=since, narration_since=narration_since))
            return
        if method == "GET" and path == "/api/trace":
            trace = session.trace()
            trace_id = (trace.get("scenario") or trace.get("dungeon") or {}).get("id", "match")
            name = f"{trace_id}-seed{trace.get('config', {}).get('seed', 0)}.trace.json"
            name = re.sub(r"[^A-Za-z0-9._-]", "-", name)
            body = (json.dumps(trace, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8", {"Content-Disposition": f'attachment; filename="{name}"'})
            return
        if method == "GET" and path == "/api/sheet":
            unknown_q = set(query) - {"id"}
            if unknown_q or len(query.get("id") or []) != 1:
                raise ApiError(400, "Use /api/sheet?id=<combatant id>.")
            cid = query["id"][0]
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", cid):
                raise ApiError(400, "Invalid combatant id.")
            self._json(200, session.party_sheet(cid))
            return
        if method == "GET" and path == "/api/builder/catalog":
            self._json(200, get_builder_catalog(session.rules, llm_profiles=session.config.llm_profiles))
            return
        if method == "GET" and path == "/api/builder/state":
            if query:
                raise ApiError(400, f"Unknown query parameter(s): {', '.join(sorted(query))}.")
            draft = session.builder_draft()
            self._json(200, {"has_draft": draft is not None, "builder_state": draft})
            return
        if method == "GET" and path == "/api/builder/export":
            if query:
                raise ApiError(400, f"Unknown query parameter(s): {', '.join(sorted(query))}.")
            mode, spec = session.export_build()
            suffix = "dungeon.json" if mode == "dungeon" else "scenario.json"
            raw_name = f"{spec.get('id') or 'custom-build'}.{suffix}"
            name = re.sub(r"[^A-Za-z0-9._-]", "-", raw_name)
            body = (json.dumps(spec, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8", {"Content-Disposition": f'attachment; filename="{name}"'})
            return
        if method == "GET" and path == "/api/builder/monsters":
            allowed_q = {"cr_min", "cr_max", "type", "coverage", "q", "limit", "offset"}
            unknown_q = set(query) - allowed_q
            if unknown_q:
                raise ApiError(400, f"Unknown query parameter(s): {', '.join(sorted(unknown_q))}.")

            def _opt_float(key: str) -> float | None:
                if key not in query or not query[key][0].strip():
                    return None
                raw_v = query[key][0].strip()
                if "/" in raw_v:
                    num, _, den = raw_v.partition("/")
                    try:
                        val = float(num) / float(den)
                    except (ValueError, ZeroDivisionError):
                        raise ApiError(400, f"'{key}' must be a valid CR number.") from None
                else:
                    try:
                        val = float(raw_v)
                    except ValueError:
                        raise ApiError(400, f"'{key}' must be a valid CR number.") from None
                if val < 0 or val > 30:
                    raise ApiError(400, f"'{key}' must be between 0 and 30.")
                return val

            def _opt_int(key: str, default: int) -> int:
                if key not in query or not query[key][0].strip():
                    return default
                raw_v = query[key][0].strip()
                if not raw_v.isdigit():
                    raise ApiError(400, f"'{key}' must be a non-negative integer.")
                return int(raw_v)

            try:
                res = search_monsters(
                    session.rules,
                    cr_min=_opt_float("cr_min"),
                    cr_max=_opt_float("cr_max"),
                    creature_type=query.get("type", [""])[0],
                    coverage=query.get("coverage", [""])[0],
                    q=query.get("q", [""])[0],
                    limit=_opt_int("limit", 50),
                    offset=_opt_int("offset", 0),
                )
            except ValueError as exc:
                raise ApiError(400, str(exc)) from None
            self._json(200, res)
            return
        if method != "POST":
            raise ApiError(405 if path in _ALL_API_PATHS else 404, "Method not allowed." if path in _ALL_API_PATHS else "Not found.")
        if path in _GET_API_PATHS and path not in _API_PATHS:
            raise ApiError(405, "Method not allowed.")
        if path not in _API_PATHS:
            raise ApiError(404, "Not found.")
        max_bytes = MAX_BUILDER_BODY_BYTES if path in _BUILDER_POST_PATHS else MAX_BODY_BYTES
        body = self._read_json(max_bytes=max_bytes)

        if path == "/api/builder/validate-pc":
            extra = set(body) - {"spec"}
            if extra or "spec" not in body:
                raise ApiError(400, "validate-pc requires only the 'spec' object.")
            self._json(200, validate_pc_spec(body["spec"], session.rules))
            return
        if path == "/api/builder/budget":
            extra = set(body) - {"party_levels", "monsters"}
            if extra or "party_levels" not in body or "monsters" not in body:
                raise ApiError(400, "budget requires only 'party_levels' and 'monsters'.")
            try:
                res = compute_encounter_budget(body["party_levels"], body["monsters"], session.rules)
            except ValueError as exc:
                raise ApiError(422, str(exc)) from None
            self._json(200, res)
            return
        if path == "/api/builder/launch":
            try:
                compiled = compile_launch_payload(body, session.rules, llm_profiles=session.config.llm_profiles)
            except KeyError as exc:
                raise ApiError(400, exc.args[0] if exc.args else str(exc)) from None
            except ValueError as exc:
                raise ApiError(422, str(exc)) from None
            state = session.launch_custom(compiled, builder_payload=body)
            self._json(200, {"ok": True, "error": None, "state": state})
            return
        if path == "/api/builder/export":
            try:
                compiled = compile_launch_payload(body, session.rules, llm_profiles=session.config.llm_profiles)
            except KeyError as exc:
                raise ApiError(400, exc.args[0] if exc.args else str(exc)) from None
            except ValueError as exc:
                raise ApiError(422, str(exc)) from None
            mode = compiled["mode"]
            spec = compiled["dungeon"] if mode == "dungeon" else compiled["scenario"]
            suffix = "dungeon.json" if mode == "dungeon" else "scenario.json"
            raw_name = f"{spec.get('id') or 'custom-build'}.{suffix}"
            name = re.sub(r"[^A-Za-z0-9._-]", "-", raw_name)
            payload_bytes = (json.dumps(spec, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            self._send(
                200,
                payload_bytes,
                "application/json; charset=utf-8",
                {"Content-Disposition": f'attachment; filename="{name}"'},
            )
            return
        if path == "/api/builder/import":
            try:
                imported = import_builder_json(body, session.rules, llm_profiles=session.config.llm_profiles)
            except KeyError as exc:
                raise ApiError(400, exc.args[0] if exc.args else str(exc)) from None
            except ValueError as exc:
                raise ApiError(422, str(exc)) from None
            self._json(200, {"ok": True, "error": None, **imported})
            return
        if path == "/api/builder/edit":
            if set(body) - {"decision"}:
                raise ApiError(400, "edit takes no fields.")
            state, draft = session.edit_builder()
            self._json(200, {"ok": True, "error": None, "state": state, "builder_state": draft})
            return
        if path == "/api/short-rest":
            extra = set(body) - {"take_rest", "plan"}
            if extra:
                raise ApiError(400, f"Unknown field(s) for short-rest: {', '.join(sorted(extra))}.")
            take_rest = body.get("take_rest", True)
            if not isinstance(take_rest, bool):
                raise ApiError(400, "'take_rest' must be a boolean.")
            plan = body.get("plan")
            if plan is not None and not isinstance(plan, dict):
                raise ApiError(400, "'plan' must be an object or null.")
            try:
                from srd2024.arena import dungeon as _dungeon_mod  # noqa: F401
            except ImportError as exc:
                raise ApiError(
                    501,
                    "Multi-room dungeon engine (srd2024.arena.dungeon) is not available yet.",
                ) from exc
            state, rest = session.submit_short_rest(take_rest=take_rest, plan=plan)
            self._json(200, {"ok": True, "error": None, "rest": rest, "state": state})
            return

        decision = body.get("decision")
        if decision is not None and not _is_int(decision):
            raise ApiError(400, "'decision' must be an integer.")

        if path == "/api/start":
            if set(body) - {"decision"}:
                raise ApiError(400, "start takes no fields; scenario, seat, seed and agents come from the command line.")
            self._json(200, {"ok": True, "error": None, "state": session.start()})
            return
        if path == "/api/restart":
            if set(body) - {"decision"}:
                raise ApiError(400, "restart takes no fields; scenario, seat, seed and agents stay fixed.")
            self._json(200, {"ok": True, "error": None, "state": session.restart()})
            return
        if path == "/api/action":
            decision_id, menu, view = session.current_menu()
            line = action_to_line(body, menu, view)
            state, error = session.submit(line, decision=decision if decision is not None else decision_id)
            self._json(422 if error else 200, {"ok": error is None, "error": error, "state": state})
            return
        if path == "/api/nl":
            if session.nl_driver is None:
                raise ApiError(404, "Natural-language mode is off. Launch with --nl-driver to enable it.")
            line = nl_to_line(body)
            state, error = session.submit(line, decision=decision)
            self._json(422 if error else 200, {"ok": error is None, "error": error, "state": state})
            return
        if path == "/api/save":
            if set(body) - {"decision"}:
                raise ApiError(400, "save takes no fields; the checkpoint path is fixed at launch.")
            if session.config.save_path is None:
                raise ApiError(409, "Saving is off. Launch with --save <path> to enable it.")
            state, error = session.submit("save", decision=decision)
            self._json(200, {"ok": error is None, "error": error, "state": state})
            return
        if path == "/api/quit":
            if set(body) - {"decision"}:
                raise ApiError(400, "quit takes no fields.")
            state, error = session.submit("quit", decision=decision)
            self._json(200, {"ok": error is None, "error": error, "state": state})
            return
        raise ApiError(404, "Not found.")  # pragma: no cover


_GET_API_PATHS = {
    "/api/state",
    "/api/trace",
    "/api/sheet",
    "/api/builder/catalog",
    "/api/builder/monsters",
    "/api/builder/state",
    "/api/builder/export",
}
_BUILDER_POST_PATHS = {
    "/api/builder/validate-pc",
    "/api/builder/budget",
    "/api/builder/launch",
    "/api/builder/export",
    "/api/builder/import",
    "/api/builder/edit",
}
_API_PATHS = {"/api/start", "/api/restart", "/api/action", "/api/nl", "/api/save", "/api/quit", "/api/short-rest", *_BUILDER_POST_PATHS}
_ALL_API_PATHS = _GET_API_PATHS | _API_PATHS


# ---- CLI -----------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="srd-web",
        description=(
            "Local browser tabletop for 5e 2024 (SRD 5.2). Same seats, drivers, checkpoints and traces as "
            "`srd-arena play`, served on 127.0.0.1 only."
        ),
    )
    p.add_argument("scenario", nargs="?", default=None, help="Built-in scenario ID or path to scenario JSON (omit to open the Custom Builder lobby).")
    p.add_argument("--builder", action="store_true", default=False, help="Open the Custom Party & Encounter Builder lobby.")
    p.add_argument("--dungeon", default=None, help="Built-in dungeon ID or path to dungeon JSON for multi-room play.")
    p.add_argument(
        "--dm-module",
        default=None,
        help="AI DM one-shot: 'fixture' or a path to a module JSON (srd2024.dm.module/1). Serves the DM lobby and fog-of-war table (#224).",
    )
    p.add_argument(
        "--director",
        action="store_true",
        default=False,
        help="With --dm-module: run the DM director (story stages, choices, crisis decisions) instead of the default DM stub (#246).",
    )
    p.add_argument("--rules", default=None, help="Path to rules.json (overrides SRD2024_RULES and dist/rules.json).")
    p.add_argument("--as", dest="play_as", default=None, help="Seat to play: a combatant ID (e.g. pc-bram), 'party', or 'dm'.")
    p.add_argument(
        "--human-reactions",
        dest="human_reactions",
        choices=list(REACTION_POLICIES),
        default="manual",
        help="Reactions the engine takes for your seats: manual (default: never casts Shield for you; Opportunity "
        "Attacks and Parry still happen), conserve (Shield only on big hits, keeps the last slot), auto (Shield on "
        "every hit it would turn), none (no reactions at all). AI seats use conserve.",
    )
    p.add_argument("--seat", dest="seats", action="append", default=None, help="Per-seat driver override '<combatant_id>=<driver_spec>' (repeatable).")
    p.add_argument("--party-agent", default="heuristic-tactical", help="AI driver for non-human party seats.")
    p.add_argument("--enemy-agent", default="heuristic-tactical", help="AI driver for non-human enemy seats.")
    p.add_argument(
        "--llm-profile",
        dest="llm_profiles",
        action="append",
        default=None,
        help="Register a server-side live LLM seat profile '<id>=<provider>:<model>[;base=...][;key_env=...][;temp=...][;label=...]' (repeatable).",
    )
    p.add_argument(
        "--allow-local-llm",
        action="store_true",
        default=False,
        help="Allow loopback OpenAI-compatible local LLM seat profiles (e.g. Ollama/vLLM on 127.0.0.1).",
    )
    p.add_argument(
        "--local-llm-base",
        default=None,
        help="Loopback base URL for --allow-local-llm (default: http://127.0.0.1:11434/v1).",
    )
    p.add_argument(
        "--local-llm-model",
        default=None,
        help="Model name for --allow-local-llm (or omit to auto-discover from <local-llm-base>/models).",
    )
    p.add_argument("--nl-driver", default=None, help="Optional LLM driver spec for natural-language orders.")
    p.add_argument(
        "--narrator",
        dest="narrator",
        default=None,
        help="Optional AI DM / Narrator spec: 'offline' or a live LLM spec (anthropic:<model>, openai:<model>, xai:<model>, gemini:<model>, openai-compat:<model>, typesafe:<model>). With --gateway: only 'offline' or 'broker' (model calls through the gateway's broker on the run's pass).",
    )
    p.add_argument("--narrator-model", default=None, help="With --dm-module --narrator llm: only gemini:gemini-4-neon (the default) (#253).")
    p.add_argument("--narrator-timeout-s", type=float, default=None, help="With --narrator llm: overall deadline for each background model call (default 20).")
    p.add_argument("--narrator-budget-usd", type=float, default=None, help="With --narrator llm: spend cap for the session (default 1.00).")
    p.add_argument("--scene-context", default=None, help="With --narrator llm: dm (default; the room story and hook set the tone, and a judge checks the text) or public (visible facts only).")
    p.add_argument(
        "--dm-style",
        dest="dm_style",
        choices=list(DM_STYLES),
        default="classic",
        help="Narrator prose style preset: classic (default), terse, or cinematic.",
    )
    p.add_argument("--api-base", default=None, help="Optional API base URL for live LLM seat or NL driver.")
    p.add_argument("--api-key-env", default=None, help="Environment variable holding the LLM API key.")
    p.add_argument("--temperature", type=float, default=0.0)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--max-rounds", type=int, default=None)
    p.add_argument("--max-actions-per-turn", type=int, default=6)
    p.add_argument("--max-retries", type=int, default=2)
    p.add_argument("--save", dest="save_path", default=None, help="Checkpoint path for the Save and Quit buttons (fixed at launch).")
    p.add_argument("--resume", dest="resume_path", default=None, help="Checkpoint JSON to resume.")
    p.add_argument("--out-trace", default=None, help="Write the final MatchTranscript JSON here (fixed at launch).")
    p.add_argument(
        "--save-build",
        dest="save_build",
        default=None,
        help="Write the compiled custom ScenarioSpec or DungeonSpec JSON here when launching from the Builder (fixed at launch).",
    )
    p.add_argument("--force", action="store_true", default=False, help="Allow overwriting an existing --save, --out-trace, or --save-build file.")
    p.add_argument("--host", default=BIND_HOST, help="Only 127.0.0.1 is accepted.")
    p.add_argument("--port", type=int, default=0, help="Port on 127.0.0.1 (default 0: pick a free port).")
    p.add_argument(
        "--gateway",
        action="store_true",
        default=False,
        help=f"Run as one tester's child behind the hosted-playtest gateway: the bearer comes from ${GATEWAY_TOKEN_ENV} and is never printed (#181).",
    )
    p.add_argument(
        "--public-origin",
        default=None,
        help="The gateway's public https:// origin, added to the Host/Origin allowlist (needs --gateway).",
    )
    p.add_argument(
        "--trace-dir",
        default=None,
        help="Gateway mode: write each finished run's trace here, as <run_id>.trace.json or offline-<n>.trace.json.",
    )
    return p


def _is_broker_narrator_spec(spec: Any) -> bool:
    return isinstance(spec, str) and spec.strip().lower() == BROKER_NARRATOR_SPEC


def _check_gateway_narrator(spec: Any) -> None:
    """In --gateway mode, refuse any narrator except absent (None), 'offline' or 'broker' (#217).

    `broker` is the only live narrator allowed there: its calls go to the gateway's broker on the run's pass. A
    direct-provider spec (gemini:, openai-compat:, ...) would need a key or endpoint of its own, so it is refused."""
    if spec is None:
        return
    if isinstance(spec, str) and spec.strip().lower() in ("offline", BROKER_NARRATOR_SPEC):
        return
    raise ValueError(
        "--narrator with a live LLM spec is not allowed with --gateway "
        "(only absent, --narrator offline or --narrator broker is allowed)."
    )


def config_from_args(args: argparse.Namespace) -> TabletopConfig:
    from srd2024.runtime.arena_bridge import _parse_scenario_arg

    if args.host != BIND_HOST:
        raise ValueError(f"srd-web only binds {BIND_HOST}; refusing --host {args.host!r}.")
    if not 0 <= int(args.port) <= 65535:
        raise ValueError("--port must be between 0 and 65535.")
    builder_mode = bool(getattr(args, "builder", False)) or (
        args.scenario is None and args.resume_path is None and getattr(args, "dungeon", None) is None
    )
    gateway = bool(getattr(args, "gateway", False))
    public_origin = getattr(args, "public_origin", None)
    if public_origin is not None and not gateway:
        raise ValueError("--public-origin needs --gateway.")
    if _is_broker_narrator_spec(getattr(args, "narrator", None)) and not gateway:
        raise ValueError("--narrator broker needs --gateway (it narrates through the playtest gateway's broker).")
    trace_dir_raw = getattr(args, "trace_dir", None)
    if trace_dir_raw is not None and not gateway:
        raise ValueError("--trace-dir needs --gateway.")
    if gateway:
        if public_origin is None:
            raise ValueError("--gateway needs --public-origin https://<host>.")
        public_origin = normalize_public_origin(public_origin)[0]
        if trace_dir_raw is None:
            raise ValueError("--gateway needs --trace-dir.")
        if args.save_path is None:
            raise ValueError("--gateway needs --save.")
        # The gateway owns LLM access: seats get a per-run pass from its broker, never a key or endpoint of their own.
        for flag, value in (
            ("--out-trace", args.out_trace),
            ("--api-base", args.api_base),
            ("--api-key-env", args.api_key_env),
            ("--nl-driver", args.nl_driver),
            ("--save-build", getattr(args, "save_build", None)),
            ("--local-llm-base", getattr(args, "local_llm_base", None)),
            ("--local-llm-model", getattr(args, "local_llm_model", None)),
        ):
            if value is not None:
                raise ValueError(f"{flag} is not allowed with --gateway.")
        _check_gateway_narrator(getattr(args, "narrator", None))
        if bool(getattr(args, "allow_local_llm", False)):
            raise ValueError("--allow-local-llm is not allowed with --gateway.")
        llm_profiles = build_llm_profile_registry(
            profile_specs=getattr(args, "llm_profiles", None),
            allow_local_llm=False,
            default_api_base=None,
            default_api_key_env=None,
            default_temperature=args.temperature,
        )
        for prof in llm_profiles.values():
            if prof.api_base is not None or prof.api_key_env is not None:
                raise ValueError(
                    f"--llm-profile '{prof.id}' endpoints and keys (base=/key_env=) are not allowed with --gateway."
                )
            check_gateway_spec(prof.driver_spec, f"--llm-profile {prof.id}")
        for flag_label, spec_val in (
            ("--party-agent", args.party_agent),
            ("--enemy-agent", args.enemy_agent),
            *(("--seat", str(raw).partition("=")[2]) for raw in args.seats or []),
        ):
            if is_llm_profile_id(spec_val):
                if spec_val not in llm_profiles:
                    raise ValueError(f"{flag_label} references unknown LLM profile {spec_val!r}.")
            else:
                check_gateway_spec(spec_val, flag_label)
    else:
        llm_profiles = build_llm_profile_registry(
            profile_specs=getattr(args, "llm_profiles", None),
            allow_local_llm=bool(getattr(args, "allow_local_llm", False)),
            local_llm_base=str(getattr(args, "local_llm_base", None) or "http://127.0.0.1:11434/v1"),
            local_llm_model=getattr(args, "local_llm_model", None),
            default_api_base=args.api_base,
            default_api_key_env=args.api_key_env,
            default_temperature=args.temperature,
        )
    if args.max_rounds is not None and args.max_rounds < 1:
        raise ValueError("--max-rounds must be >= 1.")
    if args.max_actions_per_turn < 1:
        raise ValueError("--max-actions-per-turn must be >= 1.")
    if args.max_retries < 0:
        raise ValueError("--max-retries must be >= 0.")
    save_path = Path(args.save_path).expanduser() if args.save_path else None
    out_trace = Path(args.out_trace).expanduser() if args.out_trace else None
    save_build = Path(args.save_build).expanduser() if getattr(args, "save_build", None) else None
    resume_path = Path(args.resume_path).expanduser() if args.resume_path else None
    output_paths = [("--save", save_path), ("--out-trace", out_trace), ("--save-build", save_build)]
    # After an idle reap the gateway respawns a child with `--resume X --save X`: saving over the checkpoint it
    # resumes from is the point, so that one pair needs no --force.
    gateway_resave = (
        gateway and save_path is not None and resume_path is not None and save_path.resolve() == resume_path.resolve()
    )
    for label, path in output_paths:
        if label == "--save" and gateway_resave:
            continue
        if path is not None and path.exists() and not args.force:
            raise FileExistsError(f"Refusing to overwrite '{path}' ({label}). Pass --force to replace it.")
    resolved_outputs: dict[Path, str] = {}
    for label, path in output_paths:
        if path is None:
            continue
        res = path.resolve()
        if res in resolved_outputs:
            raise ValueError(f"{resolved_outputs[res]} and {label} must be different files.")
        resolved_outputs[res] = label
    if resume_path is not None:
        load_session_checkpoint(resume_path)
    return TabletopConfig(
        scenario=_parse_scenario_arg(args.scenario) if args.scenario is not None and not builder_mode else None,
        play_as=args.play_as,
        seat_overrides=args.seats,
        party_agent=args.party_agent,
        enemy_agent=args.enemy_agent,
        nl_driver_spec=args.nl_driver,
        api_base=args.api_base,
        api_key_env=args.api_key_env,
        temperature=args.temperature,
        seed=args.seed,
        max_rounds=args.max_rounds,
        max_actions_per_turn=args.max_actions_per_turn,
        max_retries_per_action=args.max_retries,
        save_path=save_path,
        resume_path=resume_path,
        out_trace=out_trace,
        save_build=save_build,
        force=bool(args.force),
        builder_mode=builder_mode,
        dungeon=getattr(args, "dungeon", None) if not builder_mode else None,
        human_reactions=getattr(args, "human_reactions", "manual"),
        gateway=gateway,
        public_origin=public_origin,
        trace_dir=Path(trace_dir_raw).expanduser() if trace_dir_raw is not None else None,
        llm_profiles=llm_profiles,
        narrator_spec=getattr(args, "narrator", None),
        dm_style=getattr(args, "dm_style", "classic"),
    )


def build_narrator(config: TabletopConfig) -> Any:
    if config.gateway:
        _check_gateway_narrator(config.narrator_spec)
    if _is_broker_narrator_spec(config.narrator_spec):
        if not config.gateway:
            raise ValueError("--narrator broker needs --gateway (it narrates through the playtest gateway's broker).")
        return BrokerNarrator(style=config.dm_style)
    return create_narrator(
        config.narrator_spec,
        style=config.dm_style,
        api_base=config.api_base,
        api_key_env=config.api_key_env,
    )


def build_nl_driver(config: TabletopConfig, rules: RulesStore) -> BaseLLMDriver | None:
    if config.nl_driver_spec is None:
        return None
    drv = create_driver(
        config.nl_driver_spec,
        rules=rules,
        seed=config.seed,
        api_base=config.api_base,
        api_key_env=config.api_key_env,
        temperature=config.temperature,
    )
    if not isinstance(drv, BaseLLMDriver):
        raise ValueError(
            f"--nl-driver must be a live LLM driver spec (openai-compat:/anthropic:/gemini:), got {config.nl_driver_spec!r}."
        )
    return drv


def main(argv: list[str] | None = None) -> int:
    from srd2024.runtime.rules_bridge import load_rules_store

    words = [str(a) for a in (sys.argv[1:] if argv is None else argv)]
    if any(w.startswith("--dm-m") for w in words) and any(re.match(r"--?[\w-]*key", w, re.IGNORECASE) for w in words):
        # Before argparse, which would take --api-key as --api-key-env or echo its value (#253).
        print("Error: AI DM mode takes no API key option. Set $GEMINI_API_KEY in the environment.", file=sys.stderr)
        return 2
    args = build_parser().parse_args(argv)
    if args.dm_module is not None:  # AI DM mode (#224): its own handler, same security helpers
        from srd2024.dm.web import main_dm

        return main_dm(args)
    if args.director:
        print("Error: --director needs --dm-module.", file=sys.stderr)
        return 2
    if any(v is not None for v in (args.narrator_model, args.narrator_timeout_s, args.narrator_budget_usd, args.scene_context)):
        print("Error: --narrator-model, --narrator-timeout-s, --narrator-budget-usd and --scene-context need --dm-module.", file=sys.stderr)
        return 2
    try:
        config = config_from_args(args)
        rules = load_rules_store(args.rules)
        token = None
        broker = None
        if config.gateway:
            # Take the secrets out of the environment so nothing this process starts inherits them.
            token = os.environ.pop(GATEWAY_TOKEN_ENV, "").strip()
            if not _GATEWAY_TOKEN_RE.fullmatch(token):
                raise ValueError(f"--gateway needs ${GATEWAY_TOKEN_ENV}: 32+ URL-safe characters, set by the gateway.")
            broker = BrokerClient(os.environ.get(BROKER_URL_ENV, ""), os.environ.pop(BROKER_CHILD_KEY_ENV, "").strip())
        session = TabletopSession(config, rules=rules, nl_driver=build_nl_driver(config, rules), broker=broker)
        server = TabletopServer(session, port=args.port, token=token, public_origin=config.public_origin)
    except (ValueError, FileExistsError, FileNotFoundError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    if config.gateway:
        # Never print the token. The gateway already knows it and the port it chose.
        print(f"srd-web: gateway child on 127.0.0.1:{server.port} for {config.public_origin}", flush=True)
        import signal

        def _on_sigterm(_signum: int, _frame: Any) -> None:
            # The gateway's stop: unwind like Ctrl-C, so a running session pauses and saves to --save.
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, _on_sigterm)
    else:
        print("srd-web: local 5e 2024 (SRD 5.2) tabletop on 127.0.0.1 only. Open this URL (it carries this launch's token):")
        print(server.url, flush=True)
        print("Press Ctrl-C to stop. A running session pauses (and saves when --save was given).", file=sys.stderr, flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        session.shutdown(timeout=4.0 if config.gateway else 5.0)
        server.server_close()
    return 0


__all__ = [
    "ApiError",
    "TabletopConfig",
    "TabletopServer",
    "TabletopSession",
    "WebHumanDriver",
    "action_to_line",
    "build_narrator",
    "build_parser",
    "client_view",
    "config_from_args",
    "main",
    "nl_to_line",
]
