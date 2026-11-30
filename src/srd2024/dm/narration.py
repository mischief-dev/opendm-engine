"""Deterministic template narrator for the AI DM table (DM Voice, #238). No LLM, no broker.

It works for one viewer, from what that viewer's client already receives: its `PlayerView`,
and hooks already filtered by `web.hooks_for_viewer`. It never sees the module, the session
state or `dm_view`, so it can't repeat DM text (story, secret, hook or resolution text).

- Creature and object names come only from that view's party, tokens and objects. Anything
  else gets a generic phrase, and an id is never printed. A room's name (`scene_enter`) is
  used only when the viewer knows a tile of that room. A choice's prompt and option labels
  are player-facing module text (the one exception in docs/dm/CONTRACTS.md).
- `NarrationRequest.facts` is the hook payload, cut to `hook_fact_keys(hook)` (minus
  `result_dm`). Nothing is added to it.
- The one authored prose it may say is the module's declared public text (#251), passed in
  as `module.public_text(module)`: the intro at the start, and a room's description the
  first time this viewer enters it (its own `entered_by` or `PlayerView.room_id`, never
  another seat's entry or a scout). Each is its own `public_text` line, word for word in
  every narrator mode, from a `scene_enter` request whose only fact is `public_text`.
- Every string is untrusted: control and format characters and angle brackets are dropped,
  and a line is at most `max_chars` (and `NARRATION_TEXT_MAX`) long.
- No clock and no RNG: the same input always gives the same text.

`NarrationLine` has no speaker field, so `wrap_line` puts the line beside a speaker tag.
Nothing quotes an NPC yet: the filtered inputs carry no safe source for dialogue.
"""

from __future__ import annotations

import copy
import re
import unicodedata
from typing import Any, Callable

from .contracts import HOOK_TYPES, NARRATION_TEXT_MAX, NarrationLine, NarrationRequest, hook_fact_keys

NARRATOR_SETTINGS = ("off", "offline")
MAX_LINES_KEPT = 200  # per viewer; every line of the opening event is always kept too
NAME_MAX = 60
LIST_MAX = 6
PUBLIC_BEAT = "public_text"  # the web wrapper's beat for text that is always said word for word
_WORD_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_STAGE_TEXT = {
    "setup": "The story begins.",
    "complication": "The stakes rise.",
    "choice": "A decision draws near.",
    "resolved": "The story reaches its end.",
}
_OUTCOME_TEXT = {
    "victory": "The adventure ends in victory.",
    "defeat": "The adventure ends in defeat.",
    "retreat": "The adventure ends in retreat, its story unfinished.",
}


def clean_text(value: Any, limit: int = NARRATION_TEXT_MAX) -> str:
    """Plain one-line text: no control, format or surrogate characters, no angle brackets."""
    if not isinstance(value, str) or limit <= 0:
        return ""
    out = []
    for ch in value[: NARRATION_TEXT_MAX * 4]:
        cat = unicodedata.category(ch)
        if ch.isspace() or cat in ("Zl", "Zp"):
            out.append(" ")
        elif cat[0] != "C" and ch not in "<>":
            out.append(ch)
    text = " ".join("".join(out).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else []


def _strs(v: Any) -> list[str]:
    return [x for x in _list(v) if isinstance(x, str)]


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _word(v: Any) -> str:
    """An action or state slug as words, or "" when it isn't a plain slug."""
    return re.sub(r"[_-]+", " ", v).strip() if isinstance(v, str) and _WORD_RE.fullmatch(v) else ""


def _join(names: list[str]) -> str:
    names = names[:LIST_MAX]
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}" if names else ""


def _the(name: str) -> str:
    return name if name.lower().startswith(("the ", "a ", "an ")) else f"the {name}"


class ViewNames:
    """Names this viewer may read, taken only from its `PlayerView`."""

    def __init__(self, view: Any) -> None:
        view = _dict(view)
        vmap = _dict(view.get("map"))
        self.party = self._names(view.get("party"))
        self.tokens = self._names([t for t in _list(vmap.get("tokens")) if _dict(t).get("detail") != "marker"])
        self.objects = self._names(vmap.get("objects"))
        self.enemies = {t["id"] for t in _list(vmap.get("tokens")) if _dict(t).get("side") == "enemy" and isinstance(t.get("id"), str)}
        self.rooms = {t["room_id"] for t in _list(vmap.get("tiles")) if isinstance(_dict(t).get("room_id"), str)}

    @staticmethod
    def _names(recs: Any) -> dict[str, str]:
        out = {}
        for r in _list(recs):
            rid, name = _dict(r).get("id"), clean_text(_dict(r).get("name"), NAME_MAX)
            if isinstance(rid, str) and name:
                out[rid] = name
        return out

    def who(self, ident: Any, generic: str = "Someone") -> str:
        if not isinstance(ident, str):
            return generic
        return self.party.get(ident) or self.tokens.get(ident) or generic

    def thing(self, ident: Any) -> str:
        return self.objects.get(ident, "") if isinstance(ident, str) else ""

    def people(self, ids: Any) -> list[str]:
        """The named ones among `ids`; unknown ids are left out."""
        return [n for n in (self.who(i, "") for i in _strs(ids)) if n]


# ---------------------------------------------------------------------------
# Requests and templates
# ---------------------------------------------------------------------------


def build_request(hook: dict[str, Any], viewer: str, *, index: int = 0, max_chars: int = NARRATION_TEXT_MAX) -> NarrationRequest:
    """One viewer's request for one hook that viewer received."""
    name = hook["hook"]
    if name not in HOOK_TYPES:
        raise ValueError("unknown hook")
    payload = _dict(hook.get("payload"))
    keys = hook_fact_keys(name) - {"result_dm"}
    return {
        "request_id": f"{viewer}:{hook['event_id']}:{index}",
        "event_id": hook["event_id"],
        "hook": name,
        "audience": "viewer",  # the text was built from this viewer's view only
        "viewer_ids": [viewer],
        "facts": {k: copy.deepcopy(payload[k]) for k in sorted(keys) if k in payload},
        "style": "dm_voice",
        "max_chars": max_chars,
    }


def build_public_request(event_id: int, viewer: str, kind: str, text: str) -> NarrationRequest:
    """A `scene_enter` request to say one declared public text (`kind`: intro or room-<id>) as written."""
    req = build_request({"hook": "scene_enter", "event_id": event_id, "payload": {}}, viewer)
    return {**req, "request_id": f"{viewer}:{event_id}:public-{kind}", "facts": {"public_text": text}}


def _scene_enter(f: dict[str, Any], n: ViewNames, labels: dict[str, str]) -> str:
    if isinstance(f.get("public_text"), str):  # only build_public_request sets it: it isn't a hook key
        return f["public_text"]
    rid = f.get("room_id")
    room = clean_text(f.get("room_name"), NAME_MAX) if isinstance(rid, str) and rid in n.rooms else ""
    who = _join(n.people(f.get("entered_by"))) or "Someone"
    if f.get("how") == "start":
        text = f"The adventure opens: {room}." if room else "The adventure opens."
    elif f.get("how") == "scout":
        text = f"{who} looks toward {_the(room) if room else 'another area'}."
    else:
        text = f"New ground: {who} reached {_the(room) if room else 'another area'}."
    seen = n.people(f.get("visible_cast_ids")) + [x for x in map(n.thing, _strs(f.get("visible_object_ids"))) if x]
    return f"{text} In view: {_join(seen)}." if seen else text


def _encounter_start(f: dict[str, Any], n: ViewNames, labels: dict[str, str]) -> str:
    foes = n.people([e for e in _strs(f.get("enemy_ids")) if e in n.enemies])
    return f"Combat begins! In view: {_join(foes)}." if foes else "Combat begins!"


def _secret_revealed(f: dict[str, Any], n: ViewNames, labels: dict[str, str]) -> str:
    source, sid = f.get("source"), f.get("source_id")
    if source == "object" and n.thing(sid):
        return f"A secret comes to light at {_the(n.thing(sid))}."
    if source == "talk" and n.who(sid, ""):
        return f"Talking with {n.who(sid)} brings a secret to light."
    return "A secret comes to light."


def _object_used(f: dict[str, Any], n: ViewNames, labels: dict[str, str]) -> str:
    # Never mentions `secrets_revealed`: the secret_revealed hook is the one announcement.
    r = _dict(f.get("result"))
    who, thing = n.who(r.get("actor_id")), n.thing(r.get("object_id"))
    ok = r.get("success")
    verdict = "It works." if ok is True else "It doesn't work." if ok is False else ""
    if not thing:  # not an object this viewer has seen: no action, state or result detail
        return f"{who} tries something. {verdict}"
    parts = [f"{who} tries to {_word(r.get('action')) or 'use'} {_the(thing)}.", verdict]
    if _is_int(r.get("damage")) and r["damage"] > 0:
        parts.append("It takes damage.")
    before, after = r.get("state_before"), r.get("state_after")
    if r.get("broke") is True:
        parts.append("It breaks.")
    elif isinstance(before, str) and before != after and _word(after):
        parts.append(f"It is now {_word(after)}.")
    items = [_dict(t) for t in _list(r.get("items_transferred")) if isinstance(t, dict)]
    for taker in dict.fromkeys(n.who(t.get("to_id")) for t in items):
        count = sum(n.who(t.get("to_id")) == taker for t in items)
        parts.append(f"{taker} takes {'an item' if count == 1 else f'{count} items'}.")
    if r.get("noise") is True:
        parts.append("It makes noise.")
    return " ".join(p for p in parts if p)


def _arc_stage_changed(f: dict[str, Any], n: ViewNames, labels: dict[str, str]) -> str:
    stage = f.get("to_stage")  # only the standard stage names have their own line; `reason` is never read
    return _STAGE_TEXT.get(stage, "The story turns.") if isinstance(stage, str) else "The story turns."


def _choice_prompt(f: dict[str, Any], n: ViewNames, labels: dict[str, str]) -> str:
    prompt = clean_text(f.get("prompt"))
    return f"A choice lies before the party. {prompt}" if prompt else "A choice lies before the party."


def _resolution(f: dict[str, Any], n: ViewNames, labels: dict[str, str]) -> str:
    outcome = f.get("outcome")
    end = _OUTCOME_TEXT.get(outcome, "The adventure ends.") if isinstance(outcome, str) else "The adventure ends."
    facts = _dict(f.get("summary_facts"))
    label = labels.get(_choice_key(facts.get("choice_id"), facts.get("option_id")), "")
    return f"The choice is made: {label}. {end}" if label else end


def _retreat(f: dict[str, Any], n: ViewNames, labels: dict[str, str]) -> str:
    who = _join(n.people(f.get("actor_ids"))) or "Someone"
    text = f"{who} left through an exit." if isinstance(f.get("via_exit"), str) else f"{who} retreated."
    return text + (" Everyone still conscious has now left." if f.get("complete") is True else "")


def _status_of(f: Any) -> dict[str, str]:
    """`{member id: "up" | "down" | "dead"}` from a party_status payload."""
    out = {}
    for m in _list(_dict(f).get("members")):
        mid = _dict(m).get("id")
        if isinstance(mid, str):
            out[mid] = "dead" if m.get("dead") is True else "down" if m.get("down") is True else "up"
    return out


def _party_status(f: dict[str, Any], n: ViewNames, labels: dict[str, str]) -> str:
    st = _status_of(f)
    parts = []
    for state, one, many in (("dead", "is dead", "are dead"), ("down", "is down", "are down")):
        names = n.people([m for m, s in st.items() if s == state])
        if names:
            parts.append(f"{_join(names)} {one if len(names) == 1 else many}.")
    if parts or any(s != "up" for s in st.values()):
        return " ".join(parts) or "Part of the party is down."
    return "The party is on its feet." if st else "The party takes stock."


TEMPLATES: dict[str, Callable[[dict[str, Any], ViewNames, dict[str, str]], str]] = {
    "scene_enter": _scene_enter,
    "encounter_start": _encounter_start,
    "secret_revealed": _secret_revealed,
    "object_used": _object_used,
    "arc_stage_changed": _arc_stage_changed,
    "choice_prompt": _choice_prompt,
    "resolution": _resolution,
    "retreat": _retreat,
    "party_status": _party_status,
}


def narrate_request(req: NarrationRequest, names: ViewNames, labels: dict[str, str] | None = None) -> NarrationLine:
    """The template line for one request. `labels` are option labels this viewer was shown."""
    cap = req.get("max_chars")
    limit = min(cap, NARRATION_TEXT_MAX) if _is_int(cap) else NARRATION_TEXT_MAX
    return {
        "request_id": req["request_id"],
        "event_id": req["event_id"],
        "text": clean_text(TEMPLATES[req["hook"]](_dict(req.get("facts")), names, labels or {}), limit),
        "source": "offline",
        "audience": req["audience"],
        "viewer_ids": list(req["viewer_ids"]),
    }


def wrap_line(line: NarrationLine, beat: str, names: ViewNames, npc_id: Any = None) -> dict[str, Any]:
    """The web wrapper: `{speaker, beat, line}`. An NPC speaker must be a creature this
    viewer sees now (never a party member); otherwise the speaker is the narrator."""
    speaker = {"kind": "narrator"}
    if isinstance(npc_id, str) and npc_id in names.tokens and npc_id not in names.party:
        speaker = {"kind": "npc", "id": npc_id, "name": names.tokens[npc_id]}
    return {"speaker": speaker, "beat": beat, "line": line}


# ---------------------------------------------------------------------------
# One viewer's Chronicle
# ---------------------------------------------------------------------------


def _choice_key(choice_id: Any, option_id: Any) -> str:
    return f"{choice_id}\n{option_id}" if isinstance(choice_id, str) and isinstance(option_id, str) else ""


class ViewerChronicle:
    """The lines one viewer has been told, kept outside the game state.

    Text is written once, when the hook arrives, so a reconnect gets the same lines with
    the same `request_id`s even when the view has changed or the hook has aged out of it.
    """

    def __init__(self, viewer: str, public: dict[str, Any] | None = None) -> None:
        """`public` is `module.public_text(module)`: text every player may read."""
        self.viewer = viewer
        self._intro = _dict(public).get("intro")
        self._rooms = _dict(_dict(public).get("rooms"))
        self._described: set[str] = set()  # rooms whose description this viewer has been told
        self.lines: list[dict[str, Any]] = []
        self._labels: dict[str, str] = {}
        self._status: dict[str, str] = {}
        self._mode: Any = None

    def add(self, view: dict[str, Any], hooks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Narrate newly received hooks. Returns the new wrapped lines, in event order. If
        anything raises, nothing from this call is kept."""
        names, known, last = ViewNames(view), _strs(view.get("known_secrets")), view.get("event_id")
        labels, status, mode, described = dict(self._labels), dict(self._status), self._mode, set(self._described)

        def describe(rid: Any, event_id: int) -> list[dict[str, Any]]:
            if not isinstance(rid, str) or rid in described or rid not in names.rooms:
                return []
            described.add(rid)
            return self._public_line(event_id, f"room-{rid}", self._rooms.get(rid), names)

        new: list[dict[str, Any]] = []
        told: set[tuple[int, str]] = set()
        good = [h for h in hooks if self._ours(h) and _is_int(last) and 0 < h["event_id"] <= last]
        for index, h in enumerate(sorted(good, key=lambda h: h["event_id"])):
            hook, p, stopped, changed = h["hook"], _dict(h.get("payload")), False, True
            if hook == "secret_revealed" and p.get("secret_id") not in known:
                continue  # e.g. a member who already left: the party hook arrives, the secret isn't theirs
            if hook == "choice_prompt":
                for o in _list(p.get("options")):
                    label = clean_text(_dict(o).get("label"), NARRATION_TEXT_MAX // 4)
                    key = _choice_key(p.get("choice_id"), _dict(o).get("id"))
                    if label and key:
                        labels[key] = label
            if hook == "party_status":  # routine: told only when someone's state changes or a fight stops
                now = _status_of(p)
                changed = any(now[m] != status.get(m, "up") for m in now)
                stopped = mode == "combat" and p.get("mode") == "exploration"
                status, mode = now, p.get("mode")
                if not (changed or stopped):
                    continue
            line = narrate_request(build_request(h, self.viewer, index=index), names, labels)
            if stopped:
                line["text"] = clean_text(f"The fighting stops. {line['text'] if changed else ''}")
            if not line["text"] or (line["event_id"], line["text"]) in told:
                continue  # two secrets from one source read as one line
            told.add((line["event_id"], line["text"]))
            if hook == "scene_enter" and p.get("how") == "start":
                new += self._public_line(h["event_id"], "intro", self._intro, names)
            new.append(wrap_line(line, hook, names))
            if hook == "scene_enter" and p.get("how") in ("start", "enter") and self.viewer in _list(p.get("entered_by")):
                new += describe(p.get("room_id"), h["event_id"])
        if _is_int(last) and last > 0:  # the engine's hook is once per room, so a later seat's own entry has none
            new += describe(view.get("room_id"), last)
        self._labels, self._status, self._mode, self._described = labels, status, mode, described
        self.lines.extend(new)
        first = [w["line"]["event_id"] for w in self.lines[:1]]
        opening = sum(w["line"]["event_id"] in first for w in self.lines)
        if len(self.lines) > opening + MAX_LINES_KEPT:
            del self.lines[opening:-MAX_LINES_KEPT]
        return copy.deepcopy(new)

    def _public_line(self, event_id: int, kind: str, text: Any, names: ViewNames) -> list[dict[str, Any]]:
        if not isinstance(text, str) or not text:
            return []
        return [wrap_line(narrate_request(build_public_request(event_id, self.viewer, kind, text), names), PUBLIC_BEAT, names)]

    def _ours(self, h: Any) -> bool:
        """Defence in depth behind `hooks_for_viewer`."""
        h = _dict(h)
        mine = h.get("scope") == "party" or (h.get("scope") == "viewer" and self.viewer in _list(h.get("viewer_ids")))
        return mine and isinstance(h.get("hook"), str) and h["hook"] in HOOK_TYPES and _is_int(h.get("event_id"))


__all__ = [
    "MAX_LINES_KEPT",
    "NARRATOR_SETTINGS",
    "TEMPLATES",
    "ViewNames",
    "ViewerChronicle",
    "build_public_request",
    "build_request",
    "clean_text",
    "narrate_request",
    "wrap_line",
]
