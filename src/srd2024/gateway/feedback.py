"""Feedback-for-token loop and private feedback store (#182, design v2).

- After an AI-seat run that made model calls ends, the tester's next AI run is locked until they submit feedback
  for it: 3 ratings, free text (80+ chars) and, when the run left a trace, one question anchored to a real decision
  in that trace. Accepted feedback earns a run token (balance capped).
- The trace is read by the gateway from the child's fixed trace dir, never uploaded by the client. Symlinks are
  refused, size and depth are capped, and the file name comes only from a validated run id.
- Near-duplicates (word-shingle Jaccard >= 0.6 against every stored answer) are refused; one submission per run.
- Question picking and shape validation come from `srd2024.arena.playtest_feedback` (claude-code-omarchy, #181).
  Until that module is importable, a fallback that follows the same agreed spec is used.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Callable
from typing import Any

from .children import tester_dir
from .config import GatewayConfig
from .httputil import RUN_ID_RE, json_depth_ok
from .store import AuditLog, Store

DUPLICATE_JACCARD = 0.6
_WORD_RE = re.compile(r"[a-z0-9']+")

try:  # pragma: no cover - exercised once #181 lands
    from srd2024.arena.playtest_feedback import pick_decision_question as _pick
    from srd2024.arena.playtest_feedback import validate_feedback as _validate

    RULES_SOURCE = "srd2024.arena.playtest_feedback"
except ImportError:
    _pick = None
    _validate = None
    RULES_SOURCE = "fallback"

RATING_KEYS = ("fun", "clarity", "ai_quality")
MIN_TEXT_CHARS, MAX_TEXT_CHARS, MIN_TEXT_WORDS = 80, 4000, 8
MIN_ANSWER_CHARS, MAX_ANSWER_CHARS = 20, 2000


def _fallback_pick(trace: Any, run_id: str) -> dict[str, Any] | None:
    """Same contract as playtest_feedback.pick_decision_question: a deterministic (by run_id) real decision."""
    if not isinstance(run_id, str) or not RUN_ID_RE.match(run_id) or not isinstance(trace, dict):
        return None
    rooms = trace.get("rooms") if isinstance(trace.get("rooms"), list) else [trace]
    cands: list[tuple[int, dict[str, Any]]] = []
    for ri, room in enumerate(rooms[:10]):
        if not isinstance(room, dict) or not isinstance(room.get("actions"), list):
            continue
        for a in room["actions"][:5000]:
            if not isinstance(a, dict) or not isinstance(a.get("intent"), dict):
                continue
            itype = a["intent"].get("type")
            if itype not in ("attack", "cast_spell", "class_feature", "move"):
                continue
            seq, rnd, actor = a.get("seq"), a.get("round"), a.get("actor_id")
            if not (isinstance(seq, int) and isinstance(rnd, int) and isinstance(actor, str)):
                continue
            weight = 2 if a.get("driver") not in ("heuristic-tactical", "human", None) else 1
            weight += 0 if itype == "move" else 1
            name = str(a.get("actor_name") or actor)[:60]
            cands.append((weight, {"room": ri if len(rooms) > 1 else None, "seq": seq, "round": rnd,
                                   "actor_id": actor[:60], "name": name, "type": str(itype)}))
    if not cands:
        return None
    best = max(w for w, _ in cands)
    pool = [c for w, c in cands if w == best]
    h = hashlib.sha256(run_id.encode()).hexdigest()
    pick = pool[int(h[:8], 16) % len(pool)]
    verb = {"attack": "attacked", "cast_spell": "cast a spell", "class_feature": "used a feature", "move": "moved"}
    text = (f"On round {pick['round']}, {pick['name']} {verb[pick['type']]}. Was that a good call? Why or why not?")
    return {"id": "q_" + h[8:24], "text": text,
            "decision_ref": {"room": pick["room"], "seq": pick["seq"], "round": pick["round"],
                             "actor_id": pick["actor_id"]}}


def _fallback_validate(payload: Any, question: dict[str, Any] | None) -> list[str]:
    errs: list[str] = []
    if not isinstance(payload, dict):
        return ["Feedback must be a JSON object."]
    allowed = {"run_id", "ratings", "text"} | ({"answer"} if question else set())
    extra = set(payload) - allowed
    if extra:
        errs.append(f"Unknown fields: {sorted(extra)[:5]}.")
    ratings = payload.get("ratings")
    if not isinstance(ratings, dict) or set(ratings) != set(RATING_KEYS) or not all(
        isinstance(ratings[k], int) and not isinstance(ratings[k], bool) and 1 <= ratings[k] <= 5 for k in RATING_KEYS
    ):
        errs.append("ratings needs fun, clarity and ai_quality, each an integer 1-5.")
    text = payload.get("text")
    if not isinstance(text, str) or not (MIN_TEXT_CHARS <= len(text.strip()) <= MAX_TEXT_CHARS) or len(
        text.split()) < MIN_TEXT_WORDS:
        errs.append(f"text must be {MIN_TEXT_CHARS}-{MAX_TEXT_CHARS} characters and at least {MIN_TEXT_WORDS} words.")
    if question:
        ans = payload.get("answer")
        if not isinstance(ans, dict) or ans.get("question_id") != question.get("id") or not isinstance(
            ans.get("text"), str) or not (MIN_ANSWER_CHARS <= len(ans["text"].strip()) <= MAX_ANSWER_CHARS):
            errs.append(f"answer must reply to the question in {MIN_ANSWER_CHARS}-{MAX_ANSWER_CHARS} characters.")
    return errs


pick_decision_question: Callable[[Any, str], dict[str, Any] | None] = _pick or _fallback_pick
validate_feedback: Callable[[Any, dict[str, Any] | None], list[str]] = _validate or _fallback_validate


def read_trace(config: GatewayConfig, tester_id: str, run_id: str) -> dict[str, Any] | None:
    """The run's trace from the tester's own trace dir, or None. Never follows a symlink."""
    if not RUN_ID_RE.match(run_id):
        return None
    path = tester_dir(config, tester_id) / "traces" / f"{run_id}.trace.json"
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > config.limits.max_trace_bytes:
            return None
        raw = b""
        while len(raw) <= config.limits.max_trace_bytes:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            raw += chunk
        if len(raw) > config.limits.max_trace_bytes:
            return None
    finally:
        os.close(fd)
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(value, dict) or not json_depth_ok(value, 64):
        return None
    return value


def _shingles(text: str) -> set[tuple[str, ...]]:
    words = _WORD_RE.findall(text.lower())
    if len(words) < 3:
        return {tuple(words)} if words else set()
    return {tuple(words[i:i + 3]) for i in range(len(words) - 2)}


def jaccard(a: set[Any], b: set[Any]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


class Feedback:
    def __init__(self, config: GatewayConfig, store: Store, audit: AuditLog) -> None:
        self.config = config
        self.store = store
        self.audit = audit

    def pending(self, tester_id: str) -> dict[str, Any]:
        r = self.store.pending_feedback_run(tester_id)
        question = json.loads(r["question_json"]) if r is not None and r["question_json"] else None
        return {
            "locked": r is not None,
            "run_id": str(r["run_id"]) if r is not None else None,
            "tokens": self.store.token_balance(tester_id),
            "question": ({"id": question.get("id"), "text": question.get("text"),
                          "decision_ref": question.get("decision_ref")} if question else None),
        }

    def submit(self, tester_id: str, payload: Any) -> tuple[int, dict[str, Any]]:
        r = self.store.pending_feedback_run(tester_id)
        run_id = payload.get("run_id") if isinstance(payload, dict) else None
        if r is None or not isinstance(run_id, str) or run_id != r["run_id"]:
            self.audit.write("feedback_reject", tester=tester_id, reason="no_pending_run")
            return 422, {"error": "There is no run waiting for feedback with that id."}
        question = json.loads(r["question_json"]) if r["question_json"] else None
        errs = validate_feedback(payload, question)
        if errs:
            self.audit.write("feedback_reject", tester=tester_id, run=run_id, reason="invalid")
            return 422, {"error": " ".join(errs)}
        text = str(payload["text"]).strip()
        answer = str(payload["answer"]["text"]).strip() if question else ""
        mine = _shingles(text + " " + answer)
        for row in self.store.q("SELECT norm_text FROM feedback"):
            if jaccard(mine, {tuple(x) for x in json.loads(row["norm_text"])}) >= DUPLICATE_JACCARD:
                self.audit.write("feedback_reject", tester=tester_id, run=run_id, reason="near_duplicate")
                return 422, {"error": "This reads too much like earlier feedback. Tell us about this run."}
        tok = self.config.tokens
        with self.store.tx():
            self.store.x(
                "INSERT INTO feedback(run_id, tester_id, created_at, ratings_json, text, question_json, answer_text, "
                "norm_text) VALUES (?,?,?,?,?,?,?,?)",
                (run_id, tester_id, self.store.now(), json.dumps(payload["ratings"], sort_keys=True), text,
                 json.dumps(question, sort_keys=True) if question else "null", answer,
                 json.dumps(sorted(mine))),
            )
            self.store.x("UPDATE runs SET feedback_state='done' WHERE run_id=?", (run_id,))
            granted = self.store.grant_token(tester_id, cap=tok.cap, ttl_days=tok.expiry_days, source="feedback")
        self.audit.write("feedback_accept", tester=tester_id, run=run_id, granted=granted,
                         with_question=question is not None)
        return 200, {"ok": True, "granted": granted, "tokens": self.store.token_balance(tester_id)}
