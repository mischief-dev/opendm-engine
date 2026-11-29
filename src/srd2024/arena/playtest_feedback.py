"""Hosted-playtest feedback: a question anchored to a real decision, and payload validation (#181).

This module is used by the playtest gateway (#182). After an AI-seat run ends, the gateway reads the run's trace from
the child's fixed trace directory itself. `pick_decision_question` then picks one real decision from that trace for
the tester to comment on, and `validate_feedback` checks what the tester submits. Near-duplicate rejection, storage
and the run-token lock belong to the gateway.

Rules (contract v1, agreed with the gateway):
- Pure and deterministic: no I/O, clock or randomness. The same trace and run_id always give the same question.
- The trace is hostile input, because a compromised child could write anything into it. Every walk is bounded,
  every string is cleaned and capped, every value is type-checked before use, and nothing is evaluated.

Strictly Python 3.11+ stdlib.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

RUN_ID_RE = re.compile(r"^r_[A-Za-z0-9_-]{22}$")
RATING_KEYS = ("fun", "clarity", "ai_quality")
MIN_TEXT_CHARS = 80
MAX_TEXT_CHARS = 4000
MIN_TEXT_WORDS = 8
MIN_ANSWER_CHARS = 20
MAX_ANSWER_CHARS = 2000

_MAX_ROOMS = 16
_MAX_ACTIONS_PER_ROOM = 5000
_MAX_ACTIONS_TOTAL = 20000
_MAX_NAME_CHARS = 60
_MAX_ROUND = 10_000
# Choices worth asking about. Ending the turn is not a decision a tester can judge.
_DECISION_TYPES = ("attack", "cast_spell", "class_feature", "help", "dodge", "dash", "disengage", "move")
_TYPE_PRIORITY = {t: i for i, t in enumerate(_DECISION_TYPES)}
_OFFLINE_DRIVERS = re.compile(r"^(heuristic|random|scripted|human)")
_UNSAFE_CHARS = re.compile(r"[^\w .,'()&/+-]", re.UNICODE)


def _clean(value: Any, limit: int = _MAX_NAME_CHARS) -> str | None:
    """A short display string from untrusted input, or None. Only plain word characters and light punctuation stay."""
    if not isinstance(value, str):
        return None
    text = " ".join(_UNSAFE_CHARS.sub(" ", value[: limit * 4]).split())[:limit].strip()
    return text or None


def _int(value: Any, lo: int, hi: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        return None
    return value


def _action_lists(trace: Any) -> list[tuple[int | None, list[Any]]]:
    """(room index or None, actions) for a single-encounter or dungeon trace, bounded."""
    if not isinstance(trace, dict):
        return []
    if trace.get("kind") == "dungeon_trace":
        rooms = trace.get("rooms")
        if not isinstance(rooms, list):
            return []
        out: list[tuple[int | None, list[Any]]] = []
        for i, room in enumerate(rooms[:_MAX_ROOMS]):
            acts = room.get("actions") if isinstance(room, dict) else None
            if isinstance(acts, list):
                out.append((i, acts[:_MAX_ACTIONS_PER_ROOM]))
        return out
    acts = trace.get("actions")
    return [(None, acts[:_MAX_ACTIONS_PER_ROOM])] if isinstance(acts, list) else []


def _initial_names(trace: Any) -> dict[str, str]:
    """Combatant names from each encounter's `initial_state.combatants`, bounded."""
    states: list[Any] = []
    if isinstance(trace, dict):
        if trace.get("kind") == "dungeon_trace" and isinstance(trace.get("rooms"), list):
            states = [r.get("initial_state") for r in trace["rooms"][:_MAX_ROOMS] if isinstance(r, dict)]
        else:
            states = [trace.get("initial_state")]
    names: dict[str, str] = {}
    for st in states:
        combatants = st.get("combatants") if isinstance(st, dict) else None
        if not isinstance(combatants, dict):
            continue
        for cid, c in list(combatants.items())[:64]:
            name = _clean(c.get("name")) if isinstance(c, dict) else None
            if isinstance(cid, str) and len(cid) <= 80 and name and len(names) < 256:
                names.setdefault(cid, name)
    return names


def _target_name(intent: dict[str, Any], names: dict[str, str]) -> str | None:
    ids = intent.get("target_ids")
    first = ids[0] if isinstance(ids, list) and ids else intent.get("target_id")
    return names.get(first) if isinstance(first, str) else None


def _label(value: Any) -> str | None:
    text = _clean(value, 40)
    return " ".join(text.replace("_", " ").replace("-", " ").split()) if text else None


def _describe(intent: dict[str, Any], names: dict[str, str]) -> str | None:
    kind = intent.get("type")
    target = _target_name(intent, names)
    if kind == "attack":
        weapon = _label(intent.get("action") or intent.get("weapon"))
        how = f" with {weapon}" if weapon else ""
        return f"attacked {target}{how}" if target else f"made an attack{how}"
    if kind == "cast_spell":
        spell = _label(intent.get("spell")) or "a spell"
        return f"cast {spell} on {target}" if target else f"cast {spell}"
    if kind == "class_feature":
        return f"used {_label(intent.get('feature')) or 'a class feature'}" + (f" on {target}" if target else "")
    if kind == "help":
        return f"took the Help action for {target}" if target else "took the Help action"
    if kind in ("dodge", "dash", "disengage"):
        return f"took the {kind.capitalize()} action"
    if kind == "move":
        return "moved to a new position"
    return None


def pick_decision_question(trace: Any, run_id: str) -> dict[str, Any] | None:
    """One question about a real decision in `trace`, chosen deterministically by `run_id`.

    Returns `{"id", "text", "decision_ref"}`, where `decision_ref` is `{"room", "seq", "round", "actor_id"}` (room is
    None for a single encounter). Decisions made by an LLM seat come first. Only if the trace has none is any seat's
    decision used. Returns None when `run_id` is malformed or the trace has no decision to ask about.
    """
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        return None
    names = _initial_names(trace)
    candidates: list[tuple[int, int, int, dict[str, Any]]] = []  # (llm-first rank, type rank, order, ref+text)
    seen = 0
    lists = _action_lists(trace)
    # First pass: actor names, so a target can be named even when it acts later.
    for _room, acts in lists:
        for act in acts:
            seen += 1
            if seen > _MAX_ACTIONS_TOTAL:
                break
            if isinstance(act, dict) and isinstance(act.get("actor_id"), str) and len(act["actor_id"]) <= 80:
                name = _clean(act.get("actor_name"))
                if name and len(names) < 256:
                    names.setdefault(act["actor_id"], name)
    seen = 0
    for room, acts in lists:
        for act in acts:
            seen += 1
            if seen > _MAX_ACTIONS_TOTAL:
                break
            if not isinstance(act, dict) or act.get("auto_skipped") is True or act.get("forced_fallback") is True:
                continue
            intent = act.get("intent")
            if not isinstance(intent, dict) or intent.get("type") not in _TYPE_PRIORITY:
                continue
            actor_id = act.get("actor_id")
            actor = names.get(actor_id) if isinstance(actor_id, str) else None
            rnd = _int(act.get("round"), 1, _MAX_ROUND)
            seq = _int(act.get("seq"), 0, 10_000_000)
            what = _describe(intent, names)
            if actor is None or rnd is None or seq is None or what is None:
                continue
            driver = act.get("driver")
            llm = isinstance(driver, str) and not _OFFLINE_DRIVERS.match(driver)
            where = f" in room {room + 1}" if room is not None else ""
            text = (
                f"Round {rnd}{where}: {actor} {what}. Was that a good call? "
                "What would you have done, and why?"
            )
            ref = {"room": room, "seq": seq, "round": rnd, "actor_id": _clean(actor_id, 80)}
            candidates.append((0 if llm else 1, _TYPE_PRIORITY[intent["type"]], len(candidates), {"ref": ref, "text": text}))
    if not candidates:
        return None
    best_rank = min(c[0] for c in candidates)
    pool = [c for c in candidates if c[0] == best_rank]
    # Prefer real choices (attacks, spells, features) over plain movement when there are any.
    if any(c[1] < _TYPE_PRIORITY["move"] for c in pool):
        pool = [c for c in pool if c[1] < _TYPE_PRIORITY["move"]]
    digest = hashlib.sha256(run_id.encode("ascii")).digest()
    chosen = pool[int.from_bytes(digest[:8], "big") % len(pool)][3]
    ref = chosen["ref"]
    qid = "q_" + hashlib.sha256(f"{run_id}|{ref['room']}|{ref['seq']}".encode()).hexdigest()[:16]
    return {"id": qid, "text": chosen["text"], "decision_ref": ref}


def _text_errors(value: Any, label: str, lo: int, hi: int) -> list[str]:
    if not isinstance(value, str):
        return [f"'{label}' must be a string."]
    n = len(value.strip())
    if n < lo:
        return [f"'{label}' needs at least {lo} characters (got {n})."]
    if len(value) > hi:
        return [f"'{label}' must be at most {hi} characters."]
    return []


def validate_feedback(payload: Any, question: dict[str, Any] | None) -> list[str]:
    """Errors in a tester's feedback payload (an empty list means it is acceptable).

    Expected shape: `{"run_id", "ratings": {"fun", "clarity", "ai_quality"}, "text", "answer": {"question_id",
    "text"}}`. Each rating is an integer from 1 to 5. `text` has 80+ characters and 8+ words. `answer.question_id`
    must equal `question["id"]`. When `question` is None (the run had no decision to ask about), `answer` must be
    omitted or null. Unknown keys are refused.
    """
    if not isinstance(payload, dict):
        return ["Feedback must be a JSON object."]
    errors: list[str] = []
    allowed = {"run_id", "ratings", "text", "answer"}
    extra = sorted(str(k)[:40] for k in payload if k not in allowed)
    if extra:
        errors.append(f"Unknown field(s): {', '.join(extra[:5])}.")
    run_id = payload.get("run_id")
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        errors.append("'run_id' is missing or malformed.")
    ratings = payload.get("ratings")
    if not isinstance(ratings, dict):
        errors.append("'ratings' must be an object with fun, clarity and ai_quality.")
    else:
        if set(ratings) != set(RATING_KEYS):
            errors.append("'ratings' must have exactly: fun, clarity, ai_quality.")
        for key in RATING_KEYS:
            if key in ratings and _int(ratings[key], 1, 5) is None:
                errors.append(f"'ratings.{key}' must be an integer from 1 to 5.")
    text_errs = _text_errors(payload.get("text"), "text", MIN_TEXT_CHARS, MAX_TEXT_CHARS)
    if not text_errs and len(payload["text"].split()) < MIN_TEXT_WORDS:
        text_errs = [f"'text' needs at least {MIN_TEXT_WORDS} words."]
    errors.extend(text_errs)
    answer = payload.get("answer")
    if question is None:
        if answer is not None:
            errors.append("This run has no decision question, so 'answer' must be omitted.")
        return errors
    if not isinstance(answer, dict) or set(answer) != {"question_id", "text"}:
        errors.append("'answer' must be an object with exactly: question_id, text.")
        return errors
    if answer.get("question_id") != question.get("id"):
        errors.append("'answer.question_id' does not match this run's question.")
    errors.extend(_text_errors(answer.get("text"), "answer.text", MIN_ANSWER_CHARS, MAX_ANSWER_CHARS))
    return errors


__all__ = [
    "MIN_TEXT_CHARS",
    "RATING_KEYS",
    "RUN_ID_RE",
    "pick_decision_question",
    "validate_feedback",
]
