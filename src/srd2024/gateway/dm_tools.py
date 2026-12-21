"""The Master's tools through the broker (CoS 4983, Patrick: the demo runs the Master with its tools).

#182 keeps tools out of every broker call. This is the one exception, and it is narrow:

- only on ``/broker/v1/gemini/generate``, only for ``kind="dm"`` runs, only when the gateway's
  config has ``dm_tools: true``;
- every function name, in a declaration, a ``functionCall`` or a ``functionResponse``, must be
  exactly one of :data:`MASTER_TOOLS` (case-sensitive, no prefixes or patterns); anything else is
  refused with 400 before a byte goes out, and a model reply calling anything else is refused too;
- the request is rebuilt field by field from what is allowed (:func:`clean_native`), never passed
  through as sent: roles ``user``/``model``; parts are text, ``functionCall`` {name, args} or
  ``functionResponse`` {name, response}, with an optional ``thoughtSignature`` (Gemini needs it
  echoed back); declarations keep only name, description and parameters.

The model, thinking level, output clamp and billing stay the broker's, as for every call.
"""

from __future__ import annotations

import json
from typing import Any

from .httputil import BadRequest

#: Exact names of ``TOOLS`` in mischief-dev/opendm ``opendm/dm/master/master.py``
#: (what the Master declares and calls). Names only: ``parameters`` must be an
#: object and are forwarded as sent; there is no per-tool argument schema.
#: An exact set, never a pattern or prefix. ``feature`` is the nineteenth name
#: (present on opendm main, whose latest edit of that file is fa22f06).
#: opendm CoS 5731: plus ``FIGHT_TOOLS`` (opendm #420/#421, on by default since 3c0ea3c), which
#: every Master call declares while OPENDM_MASTER_FIGHT is on; without them every call was a 400.
MASTER_FIGHT_TOOLS: frozenset[str] = frozenset({
    "combat_move", "dash", "disengage", "dodge", "end_turn", "help", "ready",
})
MASTER_TOOLS: frozenset[str] = frozenset({
    "move", "door", "door_ajar", "peek", "use", "item", "hide", "influence", "demand_surrender",
    "check", "look", "loot", "rest", "feature", "attack", "cast", "choose", "reveal", "story_fact",
    "companion",  # opendm CoS 7948 (COS-179): a follower stays, leaves or follows again
    "npc_morale",  # opendm COS-184: the Master judges whether a creature loses heart, flees, surrenders or fights on
}) | MASTER_FIGHT_TOOLS
MAX_CONTENTS = 400
MAX_DECL_CHARS = 64 * 1024
_SIG_MAX = 64 * 1024


def _name(v: Any, where: str) -> str:
    if not isinstance(v, str) or v not in MASTER_TOOLS:
        raise BadRequest(400, f"{where}: not an allowed tool.")
    return v


def _obj(v: Any, where: str) -> dict[str, Any]:
    if not isinstance(v, dict):
        raise BadRequest(400, f"{where} must be an object.")
    return v


def _sig(part: dict[str, Any], out: dict[str, Any]) -> None:
    sig = part.get("thoughtSignature")
    if sig is not None:
        if not isinstance(sig, str) or len(sig) > _SIG_MAX:
            raise BadRequest(400, "thoughtSignature must be a string.")
        out["thoughtSignature"] = sig


def clean_part(part: Any) -> dict[str, Any]:
    p = _obj(part, "Each part")
    if set(p) - {"text", "thought", "functionCall", "functionResponse", "thoughtSignature"}:
        raise BadRequest(400, "A part may hold only text, functionCall or functionResponse.")
    kinds = [k for k in ("text", "functionCall", "functionResponse") if k in p]
    if len(kinds) != 1:
        raise BadRequest(400, "Each part holds exactly one of text, functionCall or functionResponse.")
    out: dict[str, Any] = {}
    if kinds[0] == "text":
        if not isinstance(p["text"], str):
            raise BadRequest(400, "text must be a string.")
        out["text"] = p["text"]
        if p.get("thought") is True:
            out["thought"] = True
    elif kinds[0] == "functionCall":
        fc = _obj(p["functionCall"], "functionCall")
        if set(fc) - {"name", "args", "id"}:
            raise BadRequest(400, "functionCall holds only name and args.")
        out["functionCall"] = {"name": _name(fc.get("name"), "functionCall"), "args": _obj(fc.get("args", {}), "args")}
    else:
        fr = _obj(p["functionResponse"], "functionResponse")
        if set(fr) - {"name", "response", "id"}:
            raise BadRequest(400, "functionResponse holds only name and response.")
        out["functionResponse"] = {"name": _name(fr.get("name"), "functionResponse"),
                                   "response": _obj(fr.get("response", {}), "response")}
    _sig(p, out)
    return out


def clean_declarations(tools: Any) -> list[dict[str, Any]]:
    """``[{"functionDeclarations": [...]}]`` with every name allowed and unique."""
    if tools is None:
        return []
    if not isinstance(tools, list) or len(tools) != 1:
        raise BadRequest(400, "tools must be [{functionDeclarations: [...]}].")
    t = _obj(tools[0], "tools[0]")
    if set(t) != {"functionDeclarations"} or not isinstance(t["functionDeclarations"], list):
        raise BadRequest(400, "tools must be [{functionDeclarations: [...]}].")
    decls, seen = [], set()
    for d in t["functionDeclarations"]:
        d = _obj(d, "A function declaration")
        if set(d) - {"name", "description", "parameters"}:
            raise BadRequest(400, "A declaration holds only name, description and parameters.")
        name = _name(d.get("name"), "declaration")
        if name in seen:
            raise BadRequest(400, "Each tool is declared once.")
        seen.add(name)
        clean = {"name": name}
        if "description" in d:
            if not isinstance(d["description"], str):
                raise BadRequest(400, "description must be a string.")
            clean["description"] = d["description"]
        if "parameters" in d:
            clean["parameters"] = _obj(d["parameters"], "parameters")
        decls.append(clean)
    if len(json.dumps(decls)) > MAX_DECL_CHARS:
        raise BadRequest(413, "Tool declarations too long.")
    return [{"functionDeclarations": decls}] if decls else []


def clean_native(body: Any) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], int]:
    """(system text, contents, tools, chars) from a native request, or BadRequest."""
    b = _obj(body, "Body")
    if set(b) - {"system_instruction", "systemInstruction", "contents", "tools", "max_tokens", "temperature",
                 "stream", "call_kind", "model", "thinking_level"}:
        raise BadRequest(400, "Unknown field in the request.")
    sys_raw = b.get("system_instruction", b.get("systemInstruction"))
    system = ""
    if sys_raw is not None:
        parts = _obj(sys_raw, "system_instruction").get("parts")
        if not isinstance(parts, list) or any(not isinstance(p, dict) or set(p) != {"text"}
                                              or not isinstance(p["text"], str) for p in parts):
            raise BadRequest(400, "system_instruction holds text parts only.")
        system = "\n\n".join(p["text"] for p in parts)
    contents_raw = b.get("contents")
    if not isinstance(contents_raw, list) or not (1 <= len(contents_raw) <= MAX_CONTENTS):
        raise BadRequest(400, f"contents must be a list of 1..{MAX_CONTENTS}.")
    contents = []
    for c in contents_raw:
        c = _obj(c, "Each content")
        if set(c) - {"role", "parts"} or c.get("role") not in ("user", "model"):
            raise BadRequest(400, "Each content has role user or model, and parts.")
        if not isinstance(c.get("parts"), list) or not c["parts"]:
            raise BadRequest(400, "Each content needs parts.")
        contents.append({"role": c["role"], "parts": [clean_part(p) for p in c["parts"]]})
    tools = clean_declarations(b.get("tools"))
    chars = len(system) + len(json.dumps(contents)) + len(json.dumps(tools))
    return system, contents, tools, chars


def reply_parts(content: Any) -> list[dict[str, Any]]:
    """The model's reply parts as the child may see them: text (thoughts dropped) and allowed calls.
    A call to anything else is refused (the caller answers 502)."""
    out = []
    for p in (content or {}).get("parts") or []:
        if not isinstance(p, dict) or p.get("thought"):
            continue
        if isinstance(p.get("text"), str):
            q: dict[str, Any] = {"text": p["text"]}
        elif isinstance(p.get("functionCall"), dict):
            fc = p["functionCall"]
            if fc.get("name") not in MASTER_TOOLS:
                raise ValueError("model called a tool outside the allowlist")
            q = {"functionCall": {"name": fc["name"], "args": fc.get("args") if isinstance(fc.get("args"), dict) else {}}}
        else:
            continue
        if isinstance(p.get("thoughtSignature"), str):
            q["thoughtSignature"] = p["thoughtSignature"]
        out.append(q)
    return out
