"""DM STUB (#224): a stand-in for the DM swarm's layer, so the web table can reach a resolution.

The DM swarm replaces this at I2. It does only what the contract lets the DM layer do: it
asks the engine, through `exploration.emit_dm_hook`, to open a module choice. It rolls
nothing and changes no other state.

Rule: in exploration, with no choice open, the first module choice that is neither open nor
answered, whose room holds a conscious party member, gets its `choice_prompt` (built by
`exploration.choice_prompt_emit`). The prompt is addressed to the human seats, so a person
makes the story choice rather than an AI seat.
"""

from __future__ import annotations

from typing import Any

from .module import room_of


def _conscious_ids(state: dict[str, Any]) -> list[str]:
    out = []
    departed = set(state.get("departed") or [])
    for p in state.get("party") or []:
        co = (state.get("carryover") or {}).get(p["id"]) or {}
        if p["id"] not in departed and co.get("alive", True) and int(co.get("hp", 1)) > 0:
            out.append(p["id"])
    return out


def stub_choice_emit(state: dict[str, Any], choice_prompt_emit: Any) -> dict[str, Any] | None:
    """The `DMHookEmit` the stub would send now, or None."""
    if state.get("mode") != "exploration" or state.get("open_choice"):
        return None
    module = state["module"]
    positions = state.get("positions") or {}
    rooms_held = {room_of(module, positions[pid]) for pid in _conscious_ids(state) if pid in positions}
    humans = [p["id"] for p in state.get("party") or [] if p.get("seat") == "human"]
    for ch in module.get("choices") or []:
        status = ((state.get("choices") or {}).get(ch["id"]) or {}).get("status")
        if status in ("open", "answered") or ch.get("room") not in rooms_held:
            continue
        emit = choice_prompt_emit(module, ch["id"])
        if humans:
            emit["payload"]["for_actor_ids"] = humans
        return emit
    return None


__all__ = ["stub_choice_emit"]
