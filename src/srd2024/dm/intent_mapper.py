"""Deterministic free text -> proposed intent (AI DM, #239). No LLM, dice or state.

A match is only a proposal: the player confirms it, and the engine still decides. Inputs
are one viewer's filtered `PlayerView` (plus, for a crisis, the caller's allowed options)
and the text. The module, the session state and the DM view are never read.

Results (plain dicts):

- `{"status": "matched", "kind": "choice" | "object", "intent": {...}}`: an exploration
  `choose` or `interact` intent whose ids all come from the view. Never carries a tool.
- `{"status": "matched", "kind": "crisis", "option": "continue" | "retreat" | "give_up"}`
- `{"status": "unclear", "message": ASK_AGAIN}`: the same bytes for every cause, so the
  reply can't be used to test what exists. It never repeats the player's text.

The grammar is closed: after one known opening ("I", "let's", ...), EVERY word must be
explained by exactly one reading, and the verb comes first. One unknown word ("later",
"iron" when no visible door is iron) makes the text unclear. Questions, quotes, control,
bidi and other symbols are unclear too, as is any word in `_STOP` (negations, conditions,
hypotheticals). So a label that itself holds a stop word can only be picked by its button.

Functions never raise, and work is bounded. Over-long or malformed input is unclear
rather than truncated, because dropping a candidate could hide an ambiguity.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from .contracts import tile_id

SAY_TEXT_MAX = 200
ASK_AGAIN = "I'm not sure what you mean. Say one thing you want to do, in a few plain words."
CRISIS_OPTIONS = ("continue", "retreat", "give_up")

_NAME_MAX = 2000
_MAX_OPTIONS = 16
_MAX_OBJECTS = 256
_MAX_ACTIONS = 16
_MAX_COORD = 100_000
_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")

_ARTICLES = frozenset({"the", "a", "an"})
_PRONOUNS = frozenset({"her", "him", "them", "it"})
# Optional in a label, but the text may use one only where the label does.
_SMALL = frozenset({"to", "of", "with", "in", "at", "on", "from", "for", "by", "and"})
_STOP = frozenset(
    "not no never none nobody nothing neither nor cannot without refuse stop avoid unless if whether "
    "maybe perhaps possibly or but either instead except should could would might may can shall "
    "what why how when where who which do does did is are was were wonder think suppose imagine pretend".split()
)
_OPENINGS: tuple[tuple[str, ...], ...] = tuple(
    sorted(
        (
            tuple(p.split())
            for p in (
                "i", "we", "i will", "we will", "i'll", "we'll", "let's", "lets", "let us", "try to",
                "i try to", "we try to", "i want to", "we want to", "i choose to", "we choose to",
            )
        ),
        key=len,
        reverse=True,
    )
)

# Verbs that mean the same thing in a story choice, applied to the label and the text alike.
_CHOICE_VERBS = {
    "release": "free", "liberate": "free", "unchain": "free", "unshackle": "free",
    "abandon": "leave", "bring": "take", "escort": "take", "deliver": "take",
}  # fmt: skip
# Extra phrasings per object action id. An action's own id always works.
_ACTION_PHRASES: dict[str, tuple[str, ...]] = {
    "close": ("shut",),
    "pick": ("pick lock on", "pick lock of", "lockpick"),
    "bash": ("smash", "batter", "bash down"),
    "pull": ("yank",),
    "push": ("shove",),
    "take": ("grab",),
}
# Whole phrases. "leave", "run", "surrender" and "stop" alone have other in-story meanings.
_CRISIS_PHRASES: dict[tuple[str, ...], str] = {
    tuple(p.split()): opt
    for opt, phrases in {
        "continue": ("continue", "keep going", "keep fighting", "fight on", "press on", "go on", "push on", "stay and fight"),
        "retreat": ("retreat", "fall back", "pull back", "flee", "escape", "run away", "withdraw", "retreat to exit"),
        "give_up": ("give up", "end run", "end adventure", "quit run", "quit adventure"),
    }.items()
    for p in phrases
}


def _unclear() -> dict[str, Any]:
    return {"status": "unclear", "message": ASK_AGAIN}


def _tokens(text: Any, limit: int, *, strict: bool) -> list[str] | None:
    """Words, NFKC casefolded, without articles. `strict` (player text) refuses any symbol
    outside plain sentence punctuation. Otherwise (view names) a symbol is a space."""
    if type(text) is not str or len(text) > limit:
        return None
    out: list[str] = []
    for ch in unicodedata.normalize("NFKC", text).casefold():
        if ch.isalnum() or unicodedata.category(ch)[0] == "M":
            out.append(ch)
        elif ch in "'’":
            out.append("'")
        elif ch in " -.,!" or not strict:
            out.append(" ")
        else:
            return None
    words = [w for w in (raw.strip("'") for raw in "".join(out).split()) if w]
    return [w for w in words if w not in _ARTICLES]


def _said(text: Any) -> list[str] | None:
    """The player's words without an opening or a closing "please"/"now". None if unclear."""
    words = _tokens(text, SAY_TEXT_MAX, strict=True)
    if not words or any(w in _STOP or w.endswith("n't") or w == "dont" for w in words):
        return None
    if words[0] == "please":
        words = words[1:]
    for opening in _OPENINGS:
        if tuple(words[: len(opening)]) == opening:
            words = words[len(opening) :]
            break
    if words and words[-1] in ("please", "now"):
        words = words[:-1]
    return words or None


def _id(value: Any) -> str | None:
    return value if type(value) is str and _ID_RE.fullmatch(value) else None


def _acting_viewer(view: Any) -> str | None:
    """The viewer's id, when the view is in exploration (the only mode with these intents)."""
    if type(view) is not dict or view.get("mode") != "exploration":
        return None
    return _id(view.get("viewer_id"))


def _capitalised(text: str) -> set[str]:
    """Casefolded words that are written with a capital: possible names."""
    return {w for raw in text.split() if raw[:1].isupper() for w in _tokens(raw, _NAME_MAX, strict=False) or []}


def _choice_cover(said: list[str], label: list[str], names: set[str], pronouns: set[str]) -> bool | None:
    """None unless `label` explains every word of `said`, in order, verb first. Otherwise, whether
    `said` covers more than half of the label. A pronoun may stand for something the
    label names, and the one shared name may stand for the label's pronoun ("leave Wren")."""
    has_pronoun = any(w in _PRONOUNS for w in label)
    core = {w for w in label if w not in _PRONOUNS and w not in _SMALL}
    if said[0] != label[0] or said[0] not in core:
        return None
    used: set[str] = set()
    ref = False
    at = -1
    for w in said:
        if w in label[at + 1 :]:  # the label's words, in the label's order
            at = label.index(w, at + 1)
            if w in core:
                used.add(w)
            ref = ref or w in _PRONOUNS
        elif (w in names) if has_pronoun else (w in pronouns):
            ref = True
        else:
            return None
    slots = len(core) + has_pronoun
    return 2 * min(slots, len(used) + ref) > slots


def map_choice(view: Any, text: Any) -> dict[str, Any]:
    """One option of the open choice this viewer may answer, or unclear."""
    viewer, said = _acting_viewer(view), _said(text)
    if viewer is None or said is None:
        return _unclear()
    choice = view.get("open_choice")
    if type(choice) is not dict:
        return _unclear()
    choice_id, options, who = _id(choice.get("choice_id")), choice.get("options"), choice.get("for_actor_ids")
    if choice_id is None or type(options) is not list or not 0 < len(options) <= _MAX_OPTIONS:
        return _unclear()
    if type(who) is not list or (who and viewer not in [w for w in who if type(w) is str]):
        return _unclear()
    prompt_text = choice.get("prompt")
    prompt = _tokens(prompt_text, _NAME_MAX, strict=False)
    if prompt is None:
        return _unclear()
    labels: list[tuple[str, list[str]]] = []
    label_names: set[str] = set()
    for opt in options:
        oid = _id(opt.get("id")) if type(opt) is dict else None
        label = _tokens(opt.get("label"), _NAME_MAX, strict=False) if oid is not None else None
        if oid is None or not label:
            return _unclear()
        label_names |= _capitalised(opt["label"].partition(" ")[2])
        labels.append((oid, [_CHOICE_VERBS.get(w, w) for w in label]))
    said = [_CHOICE_VERBS.get(w, w) for w in said]
    # A name is capitalised in the prompt and in some label, and is no label's verb.
    names = (label_names & _capitalised(prompt_text)) - {label[0] for _, label in labels}
    if len(names) > 1:
        names = set()
    pronouns = _PRONOUNS & set(prompt)
    hits = [oid for oid, label in labels if label == said]
    if not hits:
        # Uniqueness first, coverage second: a long label the words also fit is an ambiguity.
        covers = {i: _choice_cover(said, label, names, pronouns) for i, (_, label) in enumerate(labels)}
        fits = [i for i, c in covers.items() if c is not None]
        hits = [labels[fits[0]][0]] if len(fits) == 1 and covers[fits[0]] else []
    if len(hits) != 1:
        return _unclear()
    intent = {"type": "choose", "actor_id": viewer, "choice_id": choice_id, "option_id": hits[0]}
    return {"status": "matched", "kind": "choice", "intent": intent}


def _visible_objects(view: dict[str, Any]) -> list[tuple[str, list[str], list[str]]] | None:
    """(id, name words, actions) for each object on a tile the viewer sees now.

    `map.objects` also holds remembered objects (last seen, now out of view). They are
    dropped here, before any matching, so they read like objects that don't exist.
    """
    snap = view.get("map")
    if type(snap) is not dict:
        return None
    objects, visibility = snap.get("objects"), snap.get("visibility")
    if type(objects) is not list or type(visibility) is not dict or len(objects) > _MAX_OBJECTS:
        return None
    out: list[tuple[str, list[str], list[str]]] = []
    for obj in objects:
        if type(obj) is not dict or type(obj.get("pos")) is not dict:
            return None
        x, y = obj["pos"].get("x"), obj["pos"].get("y")
        if type(x) is not int or type(y) is not int or max(abs(x), abs(y)) > _MAX_COORD:
            return None
        if visibility.get(tile_id({"x": x, "y": y})) != "visible":
            continue
        oid, name, actions = _id(obj.get("id")), _tokens(obj.get("name"), _NAME_MAX, strict=False), obj.get("actions")
        if oid is None or not name or type(actions) is not list or len(actions) > _MAX_ACTIONS:
            return None
        if any(_id(a) is None for a in actions):
            return None
        out.append((oid, name, actions))
    return out


def _phrases(action: str) -> list[set[str]]:
    """Word sets that mean this action."""
    own = set(_tokens(action, 64, strict=False) or [])
    return [s for s in (own, *(set(p.split()) for p in _ACTION_PHRASES.get(action, ()))) if s]


def map_object(view: Any, text: Any) -> dict[str, Any]:
    """One currently visible object and one of the actions its ObjectView lists, or unclear."""
    viewer, said = _acting_viewer(view), _said(text)
    objects = _visible_objects(view) if viewer is not None and said is not None else None
    if not objects or said is None:
        return _unclear()
    words = {w for w in said if w not in ("this", "that")}
    # Pick the object first, with every known verb, so a bare "door" beside two doors is
    # unclear even when only one of them has that action right now.
    known = set(_ACTION_PHRASES).union(*(actions for _, _, actions in objects))
    found = ((a, [p for p in _phrases(a) if said[0] in p and p <= words]) for a in known)
    readings = {a: phrases for a, phrases in found if phrases}
    hits: list[tuple[str, list[str], set[str]]] = []
    for oid, name, actions in objects:
        if name[-1] not in words:  # the head noun: "door" in "oak door"
            continue
        named = words & set(name)
        fits = {a for a, phrases in readings.items() if any(p | named == words for p in phrases)}
        if fits:
            hits.append((oid, actions, fits))
    if len(hits) != 1:
        return _unclear()
    oid, actions, fits = hits[0]
    if len(fits) != 1 or not fits <= set(actions):
        return _unclear()
    intent = {"type": "interact", "actor_id": viewer, "object": {"actor_id": viewer, "object_id": oid, "action": fits.pop()}}
    return {"status": "matched", "kind": "object", "intent": intent}


def map_crisis(text: Any, allowed: Any) -> dict[str, Any]:
    """continue, retreat or give_up, when it is one of the caller's `allowed` options."""
    said = _said(text)
    if said is None or type(allowed) not in (list, tuple) or len(allowed) > _MAX_OPTIONS:
        return _unclear()
    option = _CRISIS_PHRASES.get(tuple(said))
    if option is None or option not in [a for a in allowed if type(a) is str]:
        return _unclear()
    return {"status": "matched", "kind": "crisis", "option": option}


def map_text(view: Any, text: Any) -> dict[str, Any]:
    """`map_choice` and `map_object` together. Text that fits both is unclear."""
    hits = [r for r in (map_choice(view, text), map_object(view, text)) if r["status"] == "matched"]
    return hits[0] if len(hits) == 1 else _unclear()


__all__ = ["ASK_AGAIN", "CRISIS_OPTIONS", "SAY_TEXT_MAX", "map_choice", "map_crisis", "map_object", "map_text"]
