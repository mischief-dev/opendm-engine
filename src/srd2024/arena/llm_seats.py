"""Server-configured Live LLM seat profiles, personas, cross-room memory, and fallback wrapper (#180).

Security boundary (#21):
- The browser NEVER supplies API keys, env var names, raw URLs, or arbitrary driver specs.
- Operators opt in at launch (`--llm-profile`, `--allow-local-llm`, `--local-llm-base`,
  `--local-llm-model`) and the server exposes only opaque `llm:<slug>` profile metadata
  in `GET /api/builder/catalog`.
- Every `LLMSeatDriver` wraps an underlying `AgentDriver` (`BaseLLMDriver` or `JevDriver`),
  injects bounded persona & party-safe cross-room dungeon memory via `extra_system_prompt`,
  reports live thinking/fallback status to `TabletopSession`, and gracefully falls back to
  `HeuristicTacticalDriver` on provider hiccups without breaking replay digests.

Strictly Python 3.11+ stdlib.
"""

from __future__ import annotations

import copy
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit

from srd2024.engine.store import RulesStore

from .agents import (
    AgentDecision,
    HeuristicTacticalDriver,
    ProviderUnavailable,
    RetryableLLMError,
    _RefuseRedirects,
    _assert_safe_llm_url,
    create_driver,
    scrub_secrets,
)
from .budget import MatchBudgetExceeded
from .human import _sanitize_hook_for_hud

MAX_PERSONA_NOTE_CHARS = 160
MAX_MEMORY_ENTRIES = 8
MAX_MEMORY_ENTRY_CHARS = 140
MAX_DISCOVERED_LOCAL_MODELS = 8
MAX_DISCOVERY_BYTES = 256 * 1024

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff]")
_PROFILE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_LLM_PROFILE_ID_RE = re.compile(r"^llm:[a-z0-9][a-z0-9_-]{0,31}$")
_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

SUPPORTED_LLM_PROVIDERS: frozenset[str] = frozenset(
    {
        "openai-compat",
        "openai",
        "xai",
        "anthropic",
        "claude-code",
        "gemini",
        "typesafe",
    }
)

PERSONA_PRESETS: tuple[dict[str, str], ...] = (
    {
        "id": "",
        "label": "Default (tactical)",
        "summary": "Concise, tactical callouts with no extra persona.",
        "prompt": "Keep table_talk brief (one short sentence) and focused on tactics.",
    },
    {
        "id": "stoic-vanguard",
        "label": "Stoic Vanguard",
        "summary": "Disciplined protector; steady callouts, shields wounded allies.",
        "prompt": (
            "Voice: Stoic Vanguard — calm, disciplined frontline protector. "
            "Prioritize holding the line and shielding wounded allies; speak in brief, steady callouts."
        ),
    },
    {
        "id": "cautious-tactician",
        "label": "Cautious Tactician",
        "summary": "Analytical; tracks slots, cover, and flanks, warns before overextending.",
        "prompt": (
            "Voice: Cautious Tactician — analytical and methodical. "
            "Mind cover, positioning, and spell slots; call out flanking risks and focus-fire priorities crisply."
        ),
    },
    {
        "id": "brash-brawler",
        "label": "Brash Brawler",
        "summary": "Bold frontline banter; celebrates big hits and challenges tough foes.",
        "prompt": (
            "Voice: Brash Brawler — bold, confident frontline fighter with punchy banter. "
            "Cheer big hits and taunt tough foes while still picking strong legal actions."
        ),
    },
    {
        "id": "sarcastic-skirmisher",
        "label": "Sarcastic Skirmisher",
        "summary": "Dry wit and sharp timing; calls out exposed or bloodied targets.",
        "prompt": (
            "Voice: Sarcastic Skirmisher — dry wit and sharp opportunistic timing. "
            "Keep table_talk wry and brief, pointing out exposed or bloodied targets."
        ),
    },
    {
        "id": "devout-healer",
        "label": "Devout Healer",
        "summary": "Compassionate anchor; tracks injured allies and offers calm encouragement.",
        "prompt": (
            "Voice: Devout Healer — compassionate, resolute anchor of the party. "
            "Watch injured allies closely and offer concise, encouraging callouts."
        ),
    },
    {
        "id": "arcane-scholar",
        "label": "Arcane Scholar",
        "summary": "Formal and precise; notes AoE geometry, concentration, and resistances.",
        "prompt": (
            "Voice: Arcane Scholar — formal, observant spellcaster. "
            "Note spell geometry, concentration, and enemy traits in crisp, scholarly phrasing."
        ),
    },
)

PERSONA_BY_ID: dict[str, dict[str, str]] = {p["id"]: p for p in PERSONA_PRESETS}


def public_persona_catalog() -> list[dict[str, str]]:
    """Safe public persona metadata for `GET /api/builder/catalog`."""
    return [
        {"id": p["id"], "label": p["label"], "summary": p["summary"]}
        for p in PERSONA_PRESETS
    ]


def sanitize_persona_note(raw: Any) -> str:
    """Validate and clean an optional custom persona flavor note (<= 160 chars)."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("'persona_note' must be a string.")
    cleaned = " ".join(_CONTROL_RE.sub(" ", raw).split())
    if len(cleaned) > MAX_PERSONA_NOTE_CHARS:
        raise ValueError(
            f"'persona_note' must be at most {MAX_PERSONA_NOTE_CHARS} characters (got {len(cleaned)})."
        )
    return scrub_secrets(cleaned)


def validate_persona_id(raw: Any) -> str:
    """Validate a persona preset ID (empty string means default)."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("'persona' must be a string.")
    pid = raw.strip()
    if pid not in PERSONA_BY_ID:
        valid = ", ".join(sorted(k for k in PERSONA_BY_ID if k))
        raise ValueError(f"Unknown persona {raw!r}. Allowed: '' (default) or {valid}.")
    return pid


def _is_loopback_url(url: str | None) -> bool:
    if not url or not isinstance(url, str):
        return False
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def _check_safe_url(url: str) -> None:
    try:
        _assert_safe_llm_url(url)
    except RuntimeError as exc:
        raise ValueError(str(exc)) from None


def assert_loopback_base_url(url: str) -> str:
    """Validate that a local LLM base URL is strictly loopback HTTP/HTTPS with no credentials."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Local LLM base URL must be a non-empty URL.")
    clean = url.strip().rstrip("/")
    _check_safe_url(clean)
    if not _is_loopback_url(clean):
        raise ValueError(
            f"--local-llm-base must point to loopback (127.0.0.1, localhost, or ::1), got {url!r}."
        )
    return clean


@dataclass(frozen=True)
class LLMSeatProfile:
    """Server-side LLM seat configuration; only `public_dict()` is exposed to the browser."""

    id: str
    label: str
    driver_spec: str
    provider: str
    model: str
    api_base: str | None = None
    api_key_env: str | None = None
    temperature: float = 0.0
    locality: str = "cloud"

    def public_dict(self) -> dict[str, str]:
        """Browser-safe metadata: never includes api_base, api_key_env, or secrets."""
        return {
            "id": self.id,
            "label": self.label,
            "provider": self.provider,
            "model": self.model,
            "locality": self.locality,
        }


def public_profile_catalog(profiles: dict[str, LLMSeatProfile] | None) -> list[dict[str, str]]:
    """Serialize registered server LLM profiles safely for `GET /api/builder/catalog`."""
    if not profiles:
        return []
    return [profiles[pid].public_dict() for pid in profiles]


def _slugify_profile_part(raw: str, fallback: str = "local") -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", str(raw or "").strip().lower()).strip("-_")
    slug = slug[:32].rstrip("-_")
    if not slug or not slug[0].isalnum():
        return fallback
    return slug


def parse_llm_profile_flag(
    raw: str,
    *,
    default_api_base: str | None = None,
    default_api_key_env: str | None = None,
    default_temperature: float = 0.0,
) -> LLMSeatProfile:
    """Parse one `--llm-profile <id>=<driver_spec>[;base=...][;key_env=...][;temp=...][;label=...]` flag."""
    if not isinstance(raw, str) or "=" not in raw:
        raise ValueError(
            f"Invalid --llm-profile {raw!r}: expected '<id>=<provider>:<model>[;base=...][;key_env=...][;temp=...][;label=...]'."
        )
    raw_id, _, rest = raw.partition("=")
    slug = raw_id.strip().lower()
    if slug.startswith("llm:"):
        slug = slug[4:]
    if not _PROFILE_SLUG_RE.match(slug):
        raise ValueError(
            f"Invalid --llm-profile id {raw_id!r}: use 1-32 lowercase alphanumeric, '-' or '_' characters."
        )
    profile_id = f"llm:{slug}"

    parts = [p.strip() for p in rest.split(";") if p.strip()]
    if not parts:
        raise ValueError(f"--llm-profile '{slug}' is missing a '<provider>:<model>' driver spec.")
    driver_spec = parts[0]
    if ":" not in driver_spec:
        raise ValueError(
            f"--llm-profile '{slug}' driver spec {driver_spec!r} must be '<provider>:<model>'."
        )
    provider, _, model = driver_spec.partition(":")
    provider = provider.strip().lower()
    model = model.strip()
    if provider not in SUPPORTED_LLM_PROVIDERS:
        allowed = ", ".join(sorted(SUPPORTED_LLM_PROVIDERS))
        raise ValueError(
            f"--llm-profile '{slug}' unsupported provider {provider!r} (supported: {allowed})."
        )
    if not model or len(model) > 160:
        raise ValueError(f"--llm-profile '{slug}' must include a valid model name.")
    canonical_spec = f"{provider}:{model}"

    api_base = default_api_base
    api_key_env = default_api_key_env
    temperature = float(default_temperature)
    label: str | None = None

    for opt in parts[1:]:
        if "=" not in opt:
            raise ValueError(f"--llm-profile '{slug}' option {opt!r} must use 'key=value' syntax.")
        k, _, v = opt.partition("=")
        key = k.strip().lower()
        val = v.strip()
        if key in ("base", "api_base"):
            if not val:
                raise ValueError(f"--llm-profile '{slug}' base URL cannot be empty.")
            _check_safe_url(val)
            api_base = val.rstrip("/")
        elif key in ("key_env", "api_key_env"):
            if not _ENV_VAR_RE.match(val):
                raise ValueError(f"--llm-profile '{slug}' invalid api_key_env {val!r}.")
            api_key_env = val
        elif key in ("temp", "temperature"):
            try:
                temperature = float(val)
            except ValueError:
                raise ValueError(f"--llm-profile '{slug}' invalid temperature {val!r}.") from None
            if not (0.0 <= temperature <= 2.0):
                raise ValueError(f"--llm-profile '{slug}' temperature must be between 0.0 and 2.0.")
        elif key == "label":
            cleaned_label = " ".join(_CONTROL_RE.sub(" ", val).split())
            if not cleaned_label:
                raise ValueError(f"--llm-profile '{slug}' label cannot be empty.")
            label = cleaned_label[:80]
        else:
            raise ValueError(
                f"--llm-profile '{slug}' unknown option {key!r} (allowed: base, key_env, temp, label)."
            )

    if api_base:
        _check_safe_url(api_base)

    locality = "local" if (provider == "openai-compat" and _is_loopback_url(api_base)) else "cloud"
    if label is None:
        prefix = "Local" if locality == "local" else provider
        label = f"{prefix}: {model}"[:80]

    return LLMSeatProfile(
        id=profile_id,
        label=label,
        driver_spec=canonical_spec,
        provider=provider,
        model=model,
        api_base=api_base,
        api_key_env=api_key_env,
        temperature=temperature,
        locality=locality,
    )


def discover_local_llm_profiles(
    api_base: str,
    *,
    temperature: float = 0.0,
    timeout_s: float = 2.0,
    http_transport: Callable[..., Any] | None = None,
) -> list[LLMSeatProfile]:
    """Probe a loopback OpenAI-compatible `/models` endpoint once at startup.

    Strictly loopback-only. Any connection/timeout/parse failure returns `[]` cleanly.
    """
    clean_base = assert_loopback_base_url(api_base)
    url = f"{clean_base}/models"
    _assert_safe_llm_url(url)

    try:
        if http_transport is not None:
            status, body_text = http_transport(url, {"Accept": "application/json"}, None, timeout_s)
            if int(status) != 200:
                return []
        else:
            req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirects())
            with opener.open(req, timeout=timeout_s) as resp:
                if getattr(resp, "status", 200) != 200:
                    return []
                raw_bytes = resp.read(MAX_DISCOVERY_BYTES + 1)
                if len(raw_bytes) > MAX_DISCOVERY_BYTES:
                    return []
                body_text = raw_bytes.decode("utf-8", errors="replace")
        data = json.loads(body_text)
    except Exception:
        return []

    raw_models = data.get("data") if isinstance(data, dict) else None
    if not isinstance(raw_models, list):
        return []

    profiles: list[LLMSeatProfile] = []
    seen_ids: set[str] = set()
    for entry in raw_models:
        if len(profiles) >= MAX_DISCOVERED_LOCAL_MODELS:
            break
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            continue
        model_name = entry["id"].strip()
        if not model_name or len(model_name) > 160:
            continue
        slug = _slugify_profile_part(f"local-{model_name}", "local")
        pid = f"llm:{slug}"
        suffix = 2
        while pid in seen_ids:
            trim = slug[: max(1, 32 - len(f"-{suffix}"))]
            pid = f"llm:{trim}-{suffix}"
            suffix += 1
        seen_ids.add(pid)
        profiles.append(
            LLMSeatProfile(
                id=pid,
                label=f"Local ({model_name})"[:80],
                driver_spec=f"openai-compat:{model_name}",
                provider="openai-compat",
                model=model_name,
                api_base=clean_base,
                api_key_env=None,
                temperature=float(temperature),
                locality="local",
            )
        )
    return profiles


def build_llm_profile_registry(
    *,
    profile_specs: list[str] | None = None,
    allow_local_llm: bool = False,
    local_llm_base: str = "http://127.0.0.1:11434/v1",
    local_llm_model: str | None = None,
    default_api_base: str | None = None,
    default_api_key_env: str | None = None,
    default_temperature: float = 0.0,
    discover_local: bool = True,
    http_transport: Callable[..., Any] | None = None,
) -> dict[str, LLMSeatProfile]:
    """Assemble the server-side `llm:<slug> -> LLMSeatProfile` registry at launch."""
    registry: dict[str, LLMSeatProfile] = {}

    if allow_local_llm:
        clean_local_base = assert_loopback_base_url(local_llm_base)
        eff_model = (local_llm_model or os.environ.get("SRD_LOCAL_LLM_MODEL") or "").strip()
        if eff_model:
            if len(eff_model) > 160:
                raise ValueError("--local-llm-model must be at most 160 characters.")
            registry["llm:local"] = LLMSeatProfile(
                id="llm:local",
                label=f"Local ({eff_model})"[:80],
                driver_spec=f"openai-compat:{eff_model}",
                provider="openai-compat",
                model=eff_model,
                api_base=clean_local_base,
                api_key_env=None,
                temperature=float(default_temperature),
                locality="local",
            )
        elif discover_local:
            for prof in discover_local_llm_profiles(
                clean_local_base,
                temperature=default_temperature,
                http_transport=http_transport,
            ):
                registry[prof.id] = prof

    # Never copy local_llm_base into default_api_base: only llm:local and /models
    # discovery use local_llm_base, so cloud profiles never send keys to loopback (#180 MF1).
    for raw in profile_specs or []:
        prof = parse_llm_profile_flag(
            raw,
            default_api_base=default_api_base,
            default_api_key_env=default_api_key_env,
            default_temperature=default_temperature,
        )
        registry[prof.id] = prof

    return registry


def is_llm_profile_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_LLM_PROFILE_ID_RE.match(value))


_ENEMY_STAT_LEAK_RE = re.compile(
    r"\b(?:HP\s*\d+\s*/\s*\d+|\d+\s*/\s*\d+\s*HP|AC\s*\d+)\b",
    re.IGNORECASE,
)


def _scrub_enemy_stats_from_hook(text: str, enemy_names: list[str]) -> str:
    cleaned = _sanitize_hook_for_hud(str(text), enemy_names)
    if enemy_names and any(name.lower() in cleaned.lower() for name in enemy_names):
        cleaned = _ENEMY_STAT_LEAK_RE.sub("[hidden]", cleaned)
    return cleaned


class SeatMemory:
    """Compact bounded cross-room memory carried alongside `party_carryover`."""

    def __init__(
        self,
        *,
        max_entries: int = MAX_MEMORY_ENTRIES,
        max_entry_chars: int = MAX_MEMORY_ENTRY_CHARS,
    ) -> None:
        self.max_entries = max(1, int(max_entries))
        self.max_entry_chars = max(24, int(max_entry_chars))
        self._entries: list[str] = []

    @property
    def entries(self) -> list[str]:
        return list(self._entries)

    def clear(self) -> None:
        self._entries.clear()

    def remember(self, text: str) -> None:
        cleaned = " ".join(_CONTROL_RE.sub(" ", scrub_secrets(str(text or ""))).split())
        if not cleaned:
            return
        if len(cleaned) > self.max_entry_chars:
            cleaned = cleaned[: self.max_entry_chars - 1].rstrip() + "…"
        if self._entries and self._entries[-1] == cleaned:
            return
        self._entries.append(cleaned)
        if len(self._entries) > self.max_entries:
            self._entries = self._entries[-self.max_entries :]

    def record_room_summary(
        self,
        *,
        room_name: str,
        winner: str,
        rounds: int,
        actor_id: str | None = None,
        party_carryover: dict[str, Any] | None = None,
        enemy_names: list[str] | None = None,
        hooks: list[str] | None = None,
    ) -> None:
        """Append a party-safe room completion memory (never exposes enemy exact HP/AC)."""
        outcome = "cleared" if winner == "party" else f"ended ({winner})"
        hp_note = ""
        if actor_id and isinstance(party_carryover, dict) and actor_id in party_carryover:
            entry = party_carryover[actor_id]
            if isinstance(entry, dict) and "hp" in entry and "hp_max" in entry:
                hp_note = f"; your HP {int(entry['hp'])}/{int(entry['hp_max'])}"
        self.remember(f"Room '{room_name}' {outcome} in {int(rounds)} rd{hp_note}.")
        if hooks:
            safe_enemies = [str(n) for n in (enemy_names or []) if n]
            sanitized = [_scrub_enemy_stats_from_hook(str(h), safe_enemies) for h in hooks[-2:] if str(h).strip()]
            if sanitized:
                self.remember(f"In {room_name}: {sanitized[-1]}")

    def record_short_rest(
        self,
        *,
        after_room_name: str,
        rest_record: dict[str, Any],
        actor_id: str | None = None,
    ) -> None:
        """Append a compact Short Rest summary for this PC."""
        if not isinstance(rest_record, dict) or not rest_record.get("taken"):
            self.remember(f"Skipped Short Rest after {after_room_name}.")
            return
        per_pc = rest_record.get("per_pc")
        if actor_id and isinstance(per_pc, dict) and isinstance(per_pc.get(actor_id), dict):
            pc_rec = per_pc[actor_id]
            healed = int(pc_rec.get("hp_healed", 0) or 0)
            dice = int(pc_rec.get("hit_dice_spent", 0) or 0)
            hp_after = pc_rec.get("hp_after")
            hp_max = pc_rec.get("hp_max")
            parts = [f"Short Rest after {after_room_name}:"]
            if dice > 0 or healed > 0:
                parts.append(f"spent {dice} HD (+{healed} HP)")
            if hp_after is not None and hp_max is not None:
                parts.append(f"now {int(hp_after)}/{int(hp_max)} HP")
            restored = pc_rec.get("features_restored") or []
            if isinstance(restored, list) and restored:
                parts.append("restored " + ", ".join(str(x) for x in restored[:3]))
            self.remember(" ".join(parts) + ".")
        else:
            self.remember(f"Party took a Short Rest after {after_room_name}.")

    def render_prompt_block(self) -> str:
        if not self._entries:
            return ""
        lines = ["Dungeon memory from earlier rooms & rests (stay consistent in voice and tactics):"]
        for item in self._entries:
            lines.append(f"- {item}")
        return "\n".join(lines)


# ----------------------------------------------------------------------
# Live LLM Seat Wrapper with Persona, Memory & Graceful Fallback
# ----------------------------------------------------------------------


def _fixed_fallback_reason(exc: BaseException) -> str:
    """Return a safe fixed fallback phrase without interpolating str(exc) (#180 MF3)."""
    if isinstance(exc, MatchBudgetExceeded):
        return "match AI budget reached"
    if isinstance(exc, ProviderUnavailable):
        if getattr(exc, "reason", None) == "out_of_credits":
            return "provider credit or quota limit reached"
        return "LLM provider unavailable or not configured"
    if isinstance(exc, (RetryableLLMError, TimeoutError, urllib.error.URLError, OSError)):
        return "LLM endpoint unreachable or timed out"
    if isinstance(exc, (ValueError, json.JSONDecodeError)):
        return "invalid LLM response format"
    return "LLM decision error"


class LLMSeatDriver:
    """Wraps a live LLM driver with persona voice, cross-room memory, thinking status, and tactical fallback."""

    def __init__(
        self,
        *,
        profile: LLMSeatProfile,
        wrapped: Any,
        fallback_driver: HeuristicTacticalDriver,
        actor_id: str | None = None,
        persona: str = "",
        persona_note: str = "",
        memory: SeatMemory | None = None,
        on_status: Callable[[dict[str, Any]], None] | None = None,
        output_fn: Callable[[str], None] | None = None,
        reraise_provider_errors: bool = False,
    ) -> None:
        self.profile = profile
        self.wrapped = wrapped
        self.fallback_driver = fallback_driver
        self.actor_id = actor_id
        self.persona = validate_persona_id(persona)
        self.persona_note = sanitize_persona_note(persona_note)
        self.memory = memory if memory is not None else SeatMemory()
        self.on_status = on_status
        self.output_fn = output_fn
        self.reraise_provider_errors = bool(reraise_provider_errors)
        self.name = str(getattr(wrapped, "name", None) or profile.driver_spec)
        self.fallback_count = 0
        self.last_fallback_reason: str | None = None

    def reset(self, seed: int | None = None) -> None:
        if hasattr(self.wrapped, "reset"):
            self.wrapped.reset(seed=seed)
        self.fallback_driver.reset(seed=seed)

    def render_system_addendum(self, observation: dict[str, Any]) -> str:
        """Build bounded persona + cross-room memory instructions for the wrapped LLM."""
        self_info = observation.get("self") if isinstance(observation, dict) else {}
        actor_name = str((self_info or {}).get("name") or self.actor_id or "Companion")
        preset = PERSONA_BY_ID.get(self.persona, PERSONA_PRESETS[0])
        blocks = [
            f"Companion roleplay context for {actor_name}:",
            preset["prompt"],
        ]
        if self.persona_note:
            blocks.append(f"Character cue: {self.persona_note}")
        blocks.append(
            'Include a brief in-character tactical callout in "table_talk" (1 short sentence, or null if repeating yourself). '
            'Keep "intent" strictly legal from legal_actions and never invent stats or dice rolls.'
        )
        mem_block = self.memory.render_prompt_block()
        if mem_block:
            blocks.append(mem_block)
        return "\n".join(blocks)

    def _emit_status(self, payload: dict[str, Any]) -> None:
        if self.on_status is None:
            return
        try:
            self.on_status(payload)
        except Exception:
            pass

    def decide(self, observation: dict[str, Any]) -> AgentDecision:
        self_info = observation.get("self") if isinstance(observation, dict) else {}
        actor_id = str((self_info or {}).get("id") or self.actor_id or "")
        actor_name = str((self_info or {}).get("name") or actor_id or "Companion")

        self._emit_status(
            {
                "phase": "thinking",
                "actor_id": actor_id,
                "actor_name": actor_name,
                "profile_id": self.profile.id,
                "label": self.profile.label,
            }
        )
        prev_extra = getattr(self.wrapped, "extra_system_prompt", None)
        try:
            if hasattr(self.wrapped, "extra_system_prompt"):
                self.wrapped.extra_system_prompt = self.render_system_addendum(observation)
            decision = self.wrapped.decide(observation)
            talk = getattr(decision, "table_talk", None)
            if isinstance(talk, str) and talk.strip():
                self.memory.remember(f'Said: "{talk.strip()}"')
            return decision
        except Exception as exc:
            if self.reraise_provider_errors and isinstance(exc, (ProviderUnavailable, MatchBudgetExceeded)):
                raise
            short_reason = _fixed_fallback_reason(exc)
            self.fallback_count += 1
            self.last_fallback_reason = short_reason
            self._emit_status(
                {
                    "phase": "fallback",
                    "actor_id": actor_id,
                    "actor_name": actor_name,
                    "profile_id": self.profile.id,
                    "label": self.profile.label,
                    "reason": short_reason,
                }
            )
            if self.output_fn is not None:
                try:
                    self.output_fn(
                        f"[LLM fallback: {actor_name} ({self.profile.label}) used tactical fallback — {short_reason}]"
                    )
                except Exception:
                    pass
            return self.fallback_driver.decide(observation)
        finally:
            if hasattr(self.wrapped, "extra_system_prompt"):
                self.wrapped.extra_system_prompt = prev_extra
            self._emit_status(
                {
                    "phase": "idle",
                    "actor_id": actor_id,
                    "actor_name": actor_name,
                    "profile_id": self.profile.id,
                    "label": self.profile.label,
                }
            )


def make_llm_driver(
    profile: LLMSeatProfile,
    *,
    rules: RulesStore,
    seed: int = 1,
    actor_id: str | None = None,
    persona: str = "",
    persona_note: str = "",
    memory: SeatMemory | None = None,
    on_status: Callable[[dict[str, Any]], None] | None = None,
    output_fn: Callable[[str], None] | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    api_key_env: str | None = None,
    temperature: float | None = None,
    http_transport: Any = None,
    reraise_provider_errors: bool = False,
) -> LLMSeatDriver:
    """Single construction seam for live LLM seat drivers (#180, shared with #181 gateway mode).

    When `base_url` or `api_key` are supplied (e.g. from `--gateway` broker exchange), they
    override `profile.api_base` / `profile.api_key_env` for the wrapped driver.
    """
    eff_base = base_url if base_url is not None else profile.api_base
    if eff_base is not None:
        _check_safe_url(eff_base)
    eff_key = api_key
    eff_key_env = None if eff_key is not None else (api_key_env if api_key_env is not None else profile.api_key_env)
    # Never fall back to OPENAI_API_KEY when talking to a loopback server with no explicit key/key_env (#180 MF2).
    if eff_key is None and eff_key_env is None and _is_loopback_url(eff_base):
        eff_key = ""
    eff_temp = profile.temperature if temperature is None else float(temperature)

    wrapped = create_driver(
        profile.driver_spec,
        rules=rules,
        seed=seed,
        api_base=eff_base,
        api_key_env=eff_key_env,
        api_key=eff_key,
        temperature=eff_temp,
        http_transport=http_transport,
    )
    fallback = HeuristicTacticalDriver(rules=rules)
    fallback.reset(seed=seed)
    return LLMSeatDriver(
        profile=profile,
        wrapped=wrapped,
        fallback_driver=fallback,
        actor_id=actor_id,
        persona=persona,
        persona_note=persona_note,
        memory=memory,
        on_status=on_status,
        output_fn=output_fn,
        reraise_provider_errors=reraise_provider_errors,
    )


__all__ = [
    "LLMSeatDriver",
    "LLMSeatProfile",
    "MAX_MEMORY_ENTRIES",
    "MAX_MEMORY_ENTRY_CHARS",
    "MAX_PERSONA_NOTE_CHARS",
    "PERSONA_BY_ID",
    "PERSONA_PRESETS",
    "SUPPORTED_LLM_PROVIDERS",
    "SeatMemory",
    "assert_loopback_base_url",
    "build_llm_profile_registry",
    "discover_local_llm_profiles",
    "is_llm_profile_id",
    "make_llm_driver",
    "parse_llm_profile_flag",
    "public_persona_catalog",
    "public_profile_catalog",
    "sanitize_persona_note",
    "validate_persona_id",
]
