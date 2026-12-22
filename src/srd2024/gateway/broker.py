"""Internal model broker: run passes + an OpenAI-compatible chat endpoint for children (#182).

Listens on 127.0.0.1 only, on its own port, never on the public listener. Children reach it at `SRD_BROKER_URL`.

- `POST /broker/runs` (child key) issues a run: a run id, a run-scoped bearer and the pinned model. It enforces
  the kill switch, the feedback lock, run tokens, a daily run count and the daily caps.
- `POST /broker/v1/chat/completions` (run bearer) forwards one call to the provider (with `"stream": true`, the
  reply's text is passed on as SSE as it arrives; checks and billing are the same). The model is pinned, tools are
  impossible (only `messages` and `max_tokens` survive), `max_tokens` is clamped, and the worst-case cost is
  reserved against the per-run, per-tester-day and global-day caps before the call, then settled from usage.
- `POST /broker/runs/<id>/end` (child key) ends the run. The gateway reads the run's trace itself; nothing the child
  says in the body is trusted beyond logging.

The provider key lives only in this process (read once at startup) and is sent only to `provider.base_url`.
"""

from __future__ import annotations

import json
import re
import math
import socket
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from . import dm_tools
from .config import THINKING_ORDER, THINKING_RESERVE_TOKENS, GatewayConfig, ModelRoute, reserve_output_tokens
from .httputil import DM_CALL_KINDS, GAME_ID_RE, RUN_ID_RE, BadRequest
from .store import AuditLog, Store, sha256_hex

Transport = Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]]
# A streaming call: (status, the response's raw lines as they arrive). Lines carry their own newline.
StreamTransport = Callable[[str, dict[str, str], bytes, float], tuple[int, Iterator[bytes]]]
# Transport outcomes that aren't HTTP answers (#200 MF1): the request may or may not have reached the provider.
NOT_SENT = 598  # connect/DNS failure: nothing was sent, nothing billed
LOST_AFTER_SEND = 599  # timeout, short read, any read error: the provider may have billed; charge the reservation
_ROLES = frozenset({"system", "user", "assistant"})
MAX_MESSAGES = 200
CHARS_PER_TOKEN_FLOOR = 2.0  # conservative prompt-token estimate for the reservation


RUN_END_DETAILS = ("ended_by_player", "ending", "limit", "deadline", "idle", "ceiling")
RUN_CALLS_PAGE = 200  # opendm CoS 5614: /broker/runs/<id>/calls returns at most this many

def urllib_transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        resp = opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        try:
            return int(exc.code), exc.read(64 * 1024)
        except Exception:  # noqa: BLE001 - a broken error body still came from the provider
            return int(exc.code), b""
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (ConnectionRefusedError, socket.gaierror)):
            return NOT_SENT, b""
        return LOST_AFTER_SEND, b""
    except (ConnectionRefusedError, socket.gaierror):
        return NOT_SENT, b""
    except Exception:  # noqa: BLE001 - timeout or anything else once the request may be out
        return LOST_AFTER_SEND, b""
    cap = 4 * 1024 * 1024
    try:
        with resp:
            data = resp.read(cap)
            # read(amt) returns a short body silently when the peer closes early: anything still owed by
            # Content-Length (or more than the cap) means the response was lost after send.
            if (resp.length or 0) > 0 or (len(data) == cap and resp.read(1)):
                return LOST_AFTER_SEND, b""
            return int(resp.status), data
    except Exception:  # noqa: BLE001 - IncompleteRead, timeout mid-body, reset: the call happened
        return LOST_AFTER_SEND, b""


MAX_STREAM_BYTES = 4 * 1024 * 1024


def urllib_stream_transport(url: str, headers: dict[str, str], body: bytes,
                            timeout: float) -> tuple[int, Iterator[bytes]]:
    """As :func:`urllib_transport`, but the body comes back line by line as the provider sends it. A
    failure while reading raises from the iterator (the caller settles it as lost after send)."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        resp = opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        try:
            return int(exc.code), iter([exc.read(64 * 1024)])
        except Exception:  # noqa: BLE001
            return int(exc.code), iter(())
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (ConnectionRefusedError, socket.gaierror)):
            return NOT_SENT, iter(())
        return LOST_AFTER_SEND, iter(())
    except (ConnectionRefusedError, socket.gaierror):
        return NOT_SENT, iter(())
    except Exception:  # noqa: BLE001
        return LOST_AFTER_SEND, iter(())

    def lines() -> Iterator[bytes]:
        total = 0
        with resp:
            while True:
                line = resp.readline(64 * 1024)
                if not line:
                    return
                total += len(line)
                if total > MAX_STREAM_BYTES:
                    raise OSError("stream too large")
                yield line

    return int(resp.status), lines()


@dataclass
class _Call:
    """One admitted call: what settling and releasing it needs."""

    call_id: str
    run_id: str
    tester_id: str
    req: dict[str, Any]
    is_dm: bool
    call_kind: str | None
    reserve: float
    audit_extra: dict[str, Any]
    route: ModelRoute


_QUOTA_DETAIL_TYPES = ("type.googleapis.com/google.rpc.QuotaFailure", "type.googleapis.com/google.rpc.RetryInfo")
_RETRY_DELAY = re.compile(r"^\d{1,6}(?:\.\d{1,3})?s$")
_QUOTA_ID = re.compile(r"^[A-Za-z0-9_.\-/]{1,120}$")


def _quota_details(raw: bytes) -> list[dict[str, Any]]:
    """The provider's own quota detail from a 429 body, reduced to the two fields a client reads (which
    quota: QuotaFailure violations' quotaId/quotaMetric; when to retry: RetryInfo.retryDelay), each checked
    against a narrow shape. Never the message, the URL, the key or anything else from the body."""
    try:
        err = json.loads(raw.decode("utf-8", errors="replace")).get("error") if raw else None
    except (ValueError, AttributeError):
        return []
    details = err.get("details") if isinstance(err, dict) else None
    out: list[dict[str, Any]] = []
    for d in details if isinstance(details, list) else ():
        kind = d.get("@type") if isinstance(d, dict) else None
        if kind == _QUOTA_DETAIL_TYPES[0]:
            vs = [{k: str(v[k]) for k in ("quotaId", "quotaMetric") if isinstance(v.get(k), str) and _QUOTA_ID.match(v[k])}
                  for v in (d.get("violations") or ())[:4] if isinstance(v, dict)]
            vs = [v for v in vs if v]
            if vs:
                out.append({"@type": kind, "violations": vs})
        elif kind == _QUOTA_DETAIL_TYPES[1] and isinstance(d.get("retryDelay"), str) and _RETRY_DELAY.match(d["retryDelay"]):
            out.append({"@type": kind, "retryDelay": d["retryDelay"]})
    return out[:4]


def _cap_reached(raw: bytes) -> bool:
    """Whether an upstream 429 body says, at its top level, ``"reason": "cap_reached"`` (opendm CoS 8033)."""
    try:
        top = json.loads(raw[:8192].decode("utf-8", errors="replace")) if raw else None
    except ValueError:
        return False
    return isinstance(top, dict) and top.get("reason") == "cap_reached"


def _upstream_error(status: int, raw: bytes = b"") -> tuple[int, dict[str, Any]]:
    """What the child gets when the provider's reply wasn't a usable success (opendm CoS 7305, 'DM hit a
    snag' on prod): a provider 429 (rate or quota) is passed on as 429, with only the quota detail
    (:func:`_quota_details`), so the client treats it as a quota error and doesn't retry a server error
    three times. Anything else stays 502.

    opendm CoS 8033: a 429 whose top-level ``reason`` is ``cap_reached`` is not the provider's quota but
    the paid game's own AI budget (the opendm Worker's egress handler meters every call against it), so
    that one word is passed on too: the child then ends the session with its budget notice instead of
    calling it an unstated quota and trying its fallbacks."""
    if status == 429:
        out: dict[str, Any] = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Model provider quota exceeded.",
                                         "details": _quota_details(raw)}, "upstream_status": 429}
        if _cap_reached(raw):
            out["error"]["message"] = "AI budget reached."
            out["reason"] = "cap_reached"
        return 429, out
    return 502, {"error": "Model provider error.", "upstream_status": status}


def _sse_json(obj: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n\n"


def _sse_delta(text: str) -> bytes:
    return _sse_json({"object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": text}}]})


def _sse_last(finish: Any, usage: Any) -> bytes:
    return _sse_json({"object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                      "usage": usage or {}})


def _merge_text(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Consecutive plain text parts (streamed pieces) as one; calls and signatures kept as they are."""
    out: list[dict[str, Any]] = []
    for p in parts:
        if out and set(p) == {"text"} and set(out[-1]) == {"text"}:
            out[-1] = {"text": out[-1]["text"] + p["text"]}
        else:
            out.append(dict(p))
    return out


def _sse_text(line: bytes) -> str:
    """The visible text in one upstream Gemini SSE line (thought parts are never passed on)."""
    if not line.startswith(b"data:"):
        return ""
    try:
        ch = json.loads(line[5:].strip() or b"null")
    except ValueError:
        return ""
    cands = ch.get("candidates") if isinstance(ch, dict) else None
    if not (isinstance(cands, list) and cands and isinstance(cands[0], dict)):
        return ""
    content = cands[0].get("content") if isinstance(cands[0].get("content"), dict) else {}
    return "".join(pt["text"] for pt in content.get("parts") or []
                   if isinstance(pt, dict) and isinstance(pt.get("text"), str) and not pt.get("thought"))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # never follow a redirect with the key
        return None


class Broker:
    def __init__(self, config: GatewayConfig, store: Store, audit: AuditLog, *,
                 tester_for_child_key: Callable[[str], str | None], killed: Callable[[], bool],
                 self_url: Callable[[], str],
                 transport: Transport = urllib_transport, api_key: str | None = None,
                 stream_transport: StreamTransport | None = urllib_stream_transport,
                 trace_reader: Callable[[str, str], dict[str, Any] | None] | None = None,
                 question_for: Callable[[dict[str, Any] | None, str], dict[str, Any] | None] | None = None,
                 ai_killed: Callable[[], bool] | None = None) -> None:
        self.config = config
        self.store = store
        self.audit = audit
        self.tester_for_child_key = tester_for_child_key
        self.killed = killed
        self.ai_killed = ai_killed or (lambda: False)
        self.self_url = self_url
        self.transport = transport
        self.stream_transport = stream_transport
        self._api_key = (api_key if api_key is not None else config.provider.read_key()) \
            if config.provider.auth == "bearer" else None
        self.trace_reader = trace_reader or (lambda tester_id, run_id: None)
        self.question_for = question_for or (lambda trace, run_id: None)
        # Lock order: always this lock first, then the store's. Provider calls run outside it.
        self._lock = threading.RLock()
        self._inflight: dict[str, tuple[str, float]] = {}  # call id -> (run_id, reserved usd)
        self._inflight_seq = 0
        # opendm CoS 6172 (B1): the paid lane's tester ids (the gateway's demo front sets it)
        self.paid_testers: set[str] = set()

    # ---- helpers

    def _reserved(self, *, run_id: str | None = None, tester_id: str | None = None,
                  paid: bool | None = None) -> float:
        total = 0.0
        for rid, usd in self._inflight.values():
            if run_id is not None and rid != run_id:
                continue
            if tester_id is not None or paid is not None:
                r = self.store.run(rid)
                if r is None:
                    continue
                if tester_id is not None and r["tester_id"] != tester_id:
                    continue
                if paid is not None and (str(r["tester_id"]) in self.paid_testers) != paid:
                    continue
            total += usd
        return total

    def _day_left(self, tester_id: str) -> tuple[float, float]:
        """(tester day left, global day left). opendm CoS 6172/6179 (B1, Patrick, Dec 6): a paid-lane
        tester has no day cap, neither caps.per_tester_day_usd nor caps.global_day_usd (inf, inf):
        a paying customer's spend is bounded by their runs a month, their turns and caps.per_run_usd,
        and no server-wide day cap may refuse them. Everyone else: per_tester_day_usd, and
        global_day_usd over everyone else's spend (the paid lane's never uses up the demo's). With no
        paid testers, global_day_usd over all spend, as before."""
        if str(tester_id) in self.paid_testers:
            return math.inf, math.inf
        caps = self.config.caps
        tester_left = caps.per_tester_day_usd - self.store.spent_today(tester_id) - self._reserved(tester_id=tester_id)
        if not self.paid_testers:
            return tester_left, caps.global_day_usd - self.store.spent_today() - self._reserved()
        return tester_left, (caps.global_day_usd - self.store.spent_today(lane=self.paid_testers, paid=False)
                             - self._reserved(paid=False))

    def daily_headroom(self, tester_id: str) -> float:
        with self._lock:
            return min(self._day_left(tester_id))

    def min_call_cost(self) -> float:
        """The reservation for the smallest possible call; a run can't start unless one call fits."""
        p = self.config.provider
        return p.pricing.cost(1000, reserve_output_tokens(p))

    # ---- POST /broker/runs

    def issue_run(self, child_key: str | None, body: Any) -> tuple[int, dict[str, Any]]:
        if self.killed():
            return 503, {"error": "Paused."}
        tester_id = self.tester_for_child_key(child_key) if child_key else None
        if tester_id is None:
            return 401, {"error": "Unknown child."}
        kind = body.get("kind") if isinstance(body, dict) else None
        if not self.config.dm_enabled:
            if kind not in ("encounter", "dungeon"):
                return 400, {"error": "kind must be 'encounter' or 'dungeon'."}
        elif kind not in ("encounter", "dungeon", "dm"):
            return 400, {"error": "kind must be 'encounter', 'dungeon', or 'dm'."}
        if kind == "dm" and self.ai_killed():
            return 503, {"error": "AI DM paused."}
        game_id: str | None = None
        if kind == "dm":
            raw_game_id = body.get("game_id")
            if not isinstance(raw_game_id, str) or not GAME_ID_RE.fullmatch(raw_game_id):
                return 400, {"error": "game_id is required for kind 'dm' (1..64 of A-Za-z0-9_-)."}
            game_id = raw_game_id
        st = self.store
        key_hash = sha256_hex(child_key or "")
        extra_audit: dict[str, Any] = {"game_id": game_id} if game_id is not None else {}
        with self._lock, st.tx():
            prev = st.open_run(tester_id, game_id=game_id)
            if prev is not None and prev["child_key_hash"] != key_hash and int(prev["expires_at"]) > st.now():
                # #72 P1: a respawned child (after an idle reap) resuming its LLM checkpoint asks again. Hand it the
                # same open run with a fresh bearer; no new token.
                run_bearer = st.reattach_run(str(prev["run_id"]), key_hash)
                self.audit.write("run_reattach", tester=tester_id, run=str(prev["run_id"]), **extra_audit)
                return 200, self._run_response(str(prev["run_id"]), run_bearer, int(prev["expires_at"]),
                                               game_id=game_id)
            if prev is not None:  # the same child starting over without ending the old pass (or an expired pass)
                self._finish(str(prev["run_id"]), tester_id, "superseded")
            if kind != "dm" and st.pending_feedback_run(tester_id) is not None:
                return 402, {"reason": "feedback_required"}
            if st.runs_today(tester_id) >= self.config.limits.max_runs_per_tester_day:
                return 429, {"error": "Too many runs today."}
            if self.daily_headroom(tester_id) < self.min_call_cost():
                self.audit.write("run_refused", tester=tester_id, reason="cap_reached", **extra_audit)
                return 402, {"reason": "cap_reached"}
            if kind != "dm" and st.token_balance(tester_id) < 1:
                return 402, {"reason": "no_tokens"}
            run_id, run_bearer = st.create_run(tester_id, kind, self.config.limits.run_ttl_s, key_hash,
                                               game_id=game_id)
            if kind != "dm":
                st.spend_token(tester_id, run_id)
            r = st.run(run_id)
        self.audit.write("run_issue", tester=tester_id, run=run_id, kind=kind,
                         tokens_left=st.token_balance(tester_id), **extra_audit)
        return 200, self._run_response(run_id, run_bearer, int(r["expires_at"]) if r is not None else 0,
                                       game_id=game_id)

    def _run_response(self, run_id: str, run_bearer: str, expires_at: int,
                      game_id: str | None = None) -> dict[str, Any]:
        resp: dict[str, Any] = {
            "run_id": run_id,
            "run_bearer": run_bearer,
            "model": self.config.provider.model,
            "base_url": f"{self.self_url()}/v1",
            "budget_usd": self.config.caps.per_run_usd,
            "expires_at": expires_at,
        }
        if game_id is not None:
            resp["game_id"] = game_id
        return resp

    # ---- POST /broker/runs/<id>/end
    # opendm CoS 5691: a demo session's own end reasons, kept as end_reason in place of finished/aborted
    # (a player's /quit read "aborted"). Anything else keeps the old words.

    def end_run(self, child_key: str | None, run_id: str, body: Any) -> tuple[int, dict[str, Any]]:
        tester_id = self.tester_for_child_key(child_key) if child_key else None
        if tester_id is None:
            return 401, {"error": "Unknown child."}
        if not RUN_ID_RE.match(run_id):
            return 404, {"error": "Unknown run."}
        r = self.store.run(run_id)
        if r is None or r["tester_id"] != tester_id:
            return 404, {"error": "Unknown run."}
        outcome = body.get("outcome") if isinstance(body, dict) else None
        detail = body.get("reason") if isinstance(body, dict) else None
        if outcome == "aborted" and detail == "error":
            reason = "error"
        elif outcome in ("finished", "aborted") and detail in RUN_END_DETAILS:
            reason = detail  # opendm CoS 5691: the ledger says how the session really ended
        elif outcome == "finished":
            reason = "finished"
        elif outcome == "aborted":
            reason = "aborted"
        else:
            reason = "abandoned"
        with self._lock:
            r = self._finish(run_id, tester_id, reason)
        return 200, {"run_id": run_id, "feedback_required": bool(r is not None and r["feedback_state"] == "owed")}

    # ---- POST /broker/runs/<id>/calls

    def run_calls(self, child_key: str | None, run_id: str, body: Any) -> tuple[int, dict[str, Any]]:
        """opendm CoS 5614: the run's billed calls after ``after`` (a call id), oldest first, at most
        ``RUN_CALLS_PAGE``: model, tokens, $ and status as the ledger has them. Every call the broker billed is
        here, including those whose client had already given up, so the child can keep a complete record."""
        tester_id = self.tester_for_child_key(child_key) if child_key else None
        if tester_id is None:
            return 401, {"error": "Unknown child."}
        r = self.store.run(run_id) if RUN_ID_RE.match(run_id) else None
        if r is None or r["tester_id"] != tester_id:
            return 404, {"error": "Unknown run."}
        after = body.get("after", 0) if isinstance(body, dict) else 0
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            return 400, {"error": "after must be a call id (an integer >= 0)."}
        return 200, {"run_id": run_id, "calls": self.store.run_calls(run_id, after, RUN_CALLS_PAGE)}

    def _finish(self, run_id: str, tester_id: str, reason: str) -> Any:
        """End a run once and decide what it owes. The child's /end body only names the reason; whether feedback is
        owed comes from the gateway's own records (calls made, the broker's cap flag) and the trace it reads itself.

        - no model calls: nothing owed, token refunded
        - error (reported by the child): nothing owed, token refunded (CTO, #183 review)
        - a readable trace with a decision: feedback owed, with the anchored question
        - no usable trace, but the broker itself refused a call on a cap: feedback owed, no question (stored aborted)
        - anything else (abandoned, finished without a trace, a cap the broker never saw, superseded, expired,
          revoked): nothing owed, no refund
        """
        r = self.store.run(run_id)
        if r is None or r["ended_at"] is not None:
            return r
        calls = int(r["calls"])
        refund = False
        question: dict[str, Any] | None = None
        trace_ok = False
        if str(r["kind"]) == "dm":
            state, refund = "none", False
        elif calls == 0 or reason == "error":
            state, refund = "none", True
        elif reason == "revoked":
            state = "none"
        else:
            trace = self.trace_reader(tester_id, run_id)
            trace_ok = trace is not None
            question = self.question_for(trace, run_id) if trace is not None else None
            if question is not None:
                state = "owed"
            elif bool(r["capped"]):
                state = "owed"  # question-less feedback, only on the broker's own cap record
            else:
                state = "none"
        r = self.store.end_run(run_id, reason, state)
        if r is None:
            return None
        self.store.set_question(run_id, question)
        refunded = self.store.refund_token(run_id, even_with_calls=True) if refund else False
        game_id = str(r["game_id"]) if r["game_id"] is not None else None
        extra_audit: dict[str, Any] = {"game_id": game_id} if game_id is not None else {}
        self.audit.write("run_end", tester=tester_id, run=run_id, reason=reason, calls=calls,
                         cost_usd=round(float(r["cost_usd"]), 6), trace_ok=trace_ok, question=question is not None,
                         capped=bool(r["capped"]), feedback=state, refunded=refunded, **extra_audit)
        return self.store.run(run_id)

    # ---- POST /broker/v1/chat/completions

    def _route(self, body: dict[str, Any]) -> tuple[ModelRoute, str]:
        """opendm CoS 5614: (the allowlisted model, the thinking level) for a request. A request may name an
        allowlisted model (any other name, or none, runs on the primary) and ask for thinking at or below that
        model's ceiling; more is lowered to the ceiling."""
        route = self.config.provider.route(body.get("model"))
        asked = body.get("thinking_level")
        if asked is None:
            return route, route.thinking_level
        if not isinstance(asked, str) or asked not in THINKING_ORDER:
            raise BadRequest(400, f"thinking_level must be one of {', '.join(THINKING_ORDER)}.")
        return route, min(asked, route.thinking_level, key=THINKING_ORDER.index)

    def _clean_request(self, body: Any, *, dm_run: bool = False) -> tuple[dict[str, Any], int, str | None]:
        p = self.config.provider
        if not isinstance(body, dict):
            raise BadRequest(400, "Body must be a JSON object.")
        msgs = body.get("messages")
        if not isinstance(msgs, list) or not (1 <= len(msgs) <= MAX_MESSAGES):
            raise BadRequest(400, f"messages must be a list of 1..{MAX_MESSAGES}.")
        clean: list[dict[str, str]] = []
        chars = 0
        for m in msgs:
            if not isinstance(m, dict) or m.get("role") not in _ROLES or not isinstance(m.get("content"), str):
                raise BadRequest(400, "Each message needs a role (system/user/assistant) and string content.")
            chars += len(m["content"])
            clean.append({"role": m["role"], "content": m["content"]})
        if chars > p.max_prompt_chars:
            raise BadRequest(413, "Prompt too long.")
        route, level = self._route(body)
        req_max = body.get("max_tokens", body.get("max_completion_tokens", route.max_tokens))
        if isinstance(req_max, bool) or not isinstance(req_max, int) or req_max < 1:
            req_max = route.max_tokens
        call_kind: str | None = None
        if dm_run:
            raw_ck = body.get("call_kind")
            if raw_ck is not None:
                if not isinstance(raw_ck, str) or raw_ck not in DM_CALL_KINDS:
                    raise BadRequest(400, "call_kind must be one of writer, judge, rewrite, ending, ending_judge, parse.")
                call_kind = raw_ck
        out: dict[str, Any] = dict(p.extra_body)
        out.update({"model": route.model, "messages": clean, "max_tokens": min(int(req_max), route.max_tokens)})
        if dm_run and "temperature" in body and body["temperature"] is not None:
            temp = body["temperature"]
            if isinstance(temp, bool) or not isinstance(temp, (int, float)):
                raise BadRequest(400, "temperature must be a finite number in [0, 1].")
            temp_f = float(temp)
            if not math.isfinite(temp_f) or not (0.0 <= temp_f <= 1.0):
                raise BadRequest(400, "temperature must be a finite number in [0, 1].")
            out["temperature"] = temp_f
        if level != "none":
            out["reasoning_effort"] = level
        return out, chars, call_kind

    def _usage_cost(self, usage: Any) -> tuple[int, int, int, float] | None:
        if not isinstance(usage, dict):
            return None

        def num(v: Any) -> int:
            return int(v) if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0

        prompt = num(usage.get("prompt_tokens"))
        completion = num(usage.get("completion_tokens"))
        total = num(usage.get("total_tokens"))
        details = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
        reasoning = num(details.get("reasoning_tokens"))
        pdetails = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
        cached = num(pdetails.get("cached_tokens"))
        if prompt == 0 and completion == 0 and total == 0:
            return None
        # Thinking is billed as output. Some endpoints fold it into completion_tokens, others report it apart; take
        # the largest consistent reading so we never undercount.
        output = max(completion, total - prompt if total else 0, completion + reasoning if not total else 0)
        cost = self.config.provider.pricing.cost(prompt, output, cached)
        return prompt, output, cached, cost

    # ---- upstream wire formats (#190)

    def _upstream_request(self, req: dict[str, Any], *, dm_run: bool = False) -> tuple[str, bytes]:
        p = self.config.provider
        if "native" in req:  # CoS 4983: the Master's tool turns (cleaned by dm_tools.clean_native)
            n = req["native"]
            gen_n: dict[str, Any] = dict(p.extra_body)
            gen_n.update({"maxOutputTokens": req["max_tokens"], "candidateCount": 1})
            if "temperature" in req:
                gen_n["temperature"] = req["temperature"]
            if req.get("reasoning_effort"):
                gen_n["thinkingConfig"] = {"thinkingLevel": req["reasoning_effort"]}
            body_n: dict[str, Any] = {"contents": n["contents"], "generationConfig": gen_n}
            if n["system"]:
                body_n["systemInstruction"] = {"parts": [{"text": n["system"]}]}
            if n["tools"]:
                body_n["tools"] = n["tools"]
            method_n = "streamGenerateContent?alt=sse" if p.gemini_stream else "generateContent"
            return f"{p.base_url}/v1beta/models/{req['model']}:{method_n}", json.dumps(body_n).encode("utf-8")
        if p.api == "openai":
            return f"{p.base_url}/chat/completions", json.dumps(req).encode("utf-8")
        system = [m["content"] for m in req["messages"] if m["role"] == "system"]
        turns = [m for m in req["messages"] if m["role"] != "system"]
        if not turns:  # system-only prompt: Gemini needs at least one content turn
            turns, system = [{"role": "user", "content": "\n\n".join(system)}], []
        gen: dict[str, Any] = dict(p.extra_body)
        gen.update({"maxOutputTokens": req["max_tokens"], "candidateCount": 1})
        if dm_run and self.config.dm_enabled and "temperature" in req:
            gen["temperature"] = req["temperature"]
        if req.get("reasoning_effort"):
            gen["thinkingConfig"] = {"thinkingLevel": req["reasoning_effort"]}
        body: dict[str, Any] = {
            "contents": [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                         for m in turns],
            "generationConfig": gen,
        }
        if system:
            body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system)}]}
        method = "streamGenerateContent?alt=sse" if p.gemini_stream else "generateContent"
        return f"{p.base_url}/v1beta/models/{req['model']}:{method}", json.dumps(body).encode("utf-8")

    def _parse_upstream(self, raw: bytes) -> tuple[dict[str, Any] | None, tuple[int, int, int, float] | None]:
        """(an OpenAI-shaped completion or None, (prompt, output, cached, usd) or None)."""
        try:
            text = raw.decode("utf-8") if raw else ""
        except UnicodeDecodeError:
            return None, None
        if self.config.provider.api == "openai":
            try:
                payload = json.loads(text) if text else None
            except ValueError:
                return None, None
            if not isinstance(payload, dict):
                return None, None
            return payload, self._usage_cost(payload.get("usage"))
        chunks: list[Any] = []
        if self.config.provider.gemini_stream:
            for line in text.splitlines():
                if line.startswith("data:"):
                    try:
                        chunks.append(json.loads(line[5:].strip()))
                    except ValueError:
                        continue
        else:
            try:
                chunks = [json.loads(text)] if text else []
            except ValueError:
                chunks = []
        parts_text: list[str] = []
        finish: str | None = None
        meta: dict[str, int] = {}
        final_meta: dict[str, int] | None = None
        for ch in chunks:
            if not isinstance(ch, dict):
                continue
            um = ch.get("usageMetadata")
            cands = ch.get("candidates")
            if isinstance(cands, list) and cands and isinstance(cands[0], dict):
                c0 = cands[0]
                content = c0.get("content") if isinstance(c0.get("content"), dict) else {}
                for part in content.get("parts") or []:
                    if isinstance(part, dict) and isinstance(part.get("text"), str) and not part.get("thought"):
                        parts_text.append(part["text"])
                if isinstance(c0.get("finishReason"), str):
                    finish = c0["finishReason"]
                    # Bill ONLY the final event's usage (#200 MF1): earlier chunks carry partial running totals.
                    final_meta = {k: v for k, v in (um or {}).items()
                                  if isinstance(v, int) and not isinstance(v, bool) and v >= 0} \
                        if isinstance(um, dict) else {}
        if not chunks:
            return None, None
        if self.config.provider.gemini_stream:
            if final_meta is None or not final_meta:
                return None, None  # truncated or no final usage: the caller charges the reservation and 502s
            meta = final_meta
        else:
            um = chunks[-1].get("usageMetadata") if isinstance(chunks[-1], dict) else None
            meta = {k: v for k, v in (um or {}).items() if isinstance(v, int) and not isinstance(v, bool) and v >= 0} \
                if isinstance(um, dict) else {}
        usage = self._gemini_usage(meta)
        reason = {"STOP": "stop", "MAX_TOKENS": "length"}.get(finish or "", (finish or "").lower() or None)
        completion = {
            "id": "", "choices": [{"message": {"role": "assistant", "content": "".join(parts_text)},
                                    "finish_reason": reason}],
            "usage": ({"prompt_tokens": usage[0], "completion_tokens": usage[1], "total_tokens": usage[0] + usage[1]}
                      if usage else {}),
        }
        return completion, usage

    def _gemini_usage(self, meta: dict[str, int]) -> tuple[int, int, int, float] | None:
        """usageMetadata -> the ledger: thoughts are billed as output, cachedContentTokenCount at the cached price,
        and anything else the total counts (e.g. tool-use prompt tokens) is charged as output so it's never lost."""
        if not meta:
            return None
        prompt = meta.get("promptTokenCount", 0)
        output = meta.get("candidatesTokenCount", 0) + meta.get("thoughtsTokenCount", 0)
        total = meta.get("totalTokenCount", 0)
        if total > prompt + output:
            output = total - prompt
        cached = meta.get("cachedContentTokenCount", 0)
        if prompt == 0 and output == 0:
            return None
        return prompt, output, cached, self.config.provider.pricing.cost(prompt, output, cached)

    def _admit(self, run_bearer: str | None, body: Any,
               clean: Callable[..., tuple[dict[str, Any], int, str | None]] | None = None,
               ) -> tuple[tuple[int, dict[str, Any]] | None, Any]:
        """Every check before a call goes out (run, kill switches, the request, the caps), then the
        reservation. (error reply, None) or (None, the call's context)."""
        if self.killed():
            return (503, {"error": "Paused."}), None
        r = self.store.run_by_bearer(run_bearer) if run_bearer else None
        if r is None:
            return (401, {"error": "Unknown run."}), None
        if str(r["kind"]) == "dm" and self.ai_killed():
            return (503, {"error": "AI DM paused."}), None
        run_id, tester_id = str(r["run_id"]), str(r["tester_id"])
        game_id = str(r["game_id"]) if r["game_id"] is not None else None
        if r["ended_at"] is not None:
            return (402, {"error": "Run ended.", "reason": "run_ended"}), None
        if int(r["expires_at"]) <= self.store.now():
            with self._lock:
                self._finish(run_id, tester_id, "expired")
            return (402, {"error": "Run expired.", "reason": "run_ended"}), None
        is_dm = str(r["kind"]) == "dm" and self.config.dm_enabled
        try:
            req, chars, call_kind = (clean or self._clean_request)(body, dm_run=is_dm)
        except BadRequest as exc:
            return (exc.status, {"error": exc.message}), None
        audit_extra: dict[str, Any] = {}
        if game_id is not None:
            audit_extra["game_id"] = game_id
        if call_kind is not None:
            audit_extra["call_kind"] = call_kind
        caps = self.config.caps
        route = self.config.provider.route(req["model"])
        reserve = route.pricing.cost(math.ceil(chars / CHARS_PER_TOKEN_FLOOR) + 64, req["max_tokens"]
                                     + THINKING_RESERVE_TOKENS[req.get("reasoning_effort") or "none"])
        with self._lock:
            run_left = caps.per_run_usd - float(self.store.run(run_id)["cost_usd"]) - self._reserved(run_id=run_id)
            tester_left, global_left = self._day_left(tester_id)
            which = ("run" if reserve > run_left else "tester_day" if reserve > tester_left
                     else "global_day" if reserve > global_left else None)
            if which is not None:
                self.store.mark_capped(run_id)
                self.audit.write("call_refused", tester=tester_id, run=run_id, cap=which,
                                 reserve_usd=round(reserve, 6), **audit_extra)
                return (402, {"error": "AI budget reached.", "reason": "cap_reached", "cap": which}), None
            self._inflight_seq += 1
            call_id = str(self._inflight_seq)
            self._inflight[call_id] = (run_id, reserve)
        return None, _Call(call_id, run_id, tester_id, req, is_dm, call_kind, reserve, audit_extra, route)

    def _headers(self) -> dict[str, str]:
        p = self.config.provider
        headers = {"Content-Type": "application/json"}
        if p.auth == "bearer":
            if p.api == "gemini":
                headers["x-goog-api-key"] = str(self._api_key)
            else:
                headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _settle(self, c: "_Call", status: int, raw: bytes) -> dict[str, Any] | None:
        return self._settle_usage(c, status, raw)[0]

    def _settle_usage(self, c: "_Call", status: int, raw: bytes
                      ) -> tuple[dict[str, Any] | None, tuple[int, int, int, float] | None]:
        """Record the call's cost from the provider's final usage (or the reservation when a call that went
        out has none) and return the parsed completion, if any."""
        payload, usage = self._parse_upstream(raw) if status != LOST_AFTER_SEND else (None, None)
        if usage is None and (200 <= status < 300 or status == LOST_AFTER_SEND):
            # No settled usage for a call that went out (or may have): charge the worst-case reservation.
            prompt, output, cached, cost = 0, 0, 0, c.reserve
        elif usage is None:
            prompt, output, cached, cost = 0, 0, 0, 0.0
        else:  # priced at the model that ran (CoS 5614), not the primary
            prompt, output, cached = usage[:3]
            cost = c.route.pricing.cost(prompt, output, cached)
            usage = (prompt, output, cached, cost)
        self.store.record_call(c.run_id, c.tester_id, prompt, output, cost, status, cached, call_kind=c.call_kind,
                               model=c.route.model)
        self.audit.write("model_call", tester=c.tester_id, run=c.run_id, status=status, prompt_tokens=prompt,
                         output_tokens=output, cached_tokens=cached, cost_usd=round(cost, 6), model=c.route.model,
                         **c.audit_extra)
        return payload, usage

    def _release(self, c: "_Call") -> None:
        with self._lock:
            self._inflight.pop(c.call_id, None)

    def chat(self, run_bearer: str | None, body: Any) -> tuple[int, dict[str, Any]]:
        err, c = self._admit(run_bearer, body)
        if err is not None:
            return err
        p = self.config.provider
        try:
            url, wire = self._upstream_request(c.req, dm_run=c.is_dm)
            try:
                status, raw = self.transport(url, self._headers(), wire, p.timeout_s)
            except Exception:  # noqa: BLE001 - a transport that raises after send: treat the call as made
                status, raw = LOST_AFTER_SEND, b""
            payload = self._settle(c, status, raw)
        finally:
            self._release(c)
        if not (200 <= status < 300) or not isinstance(payload, dict):
            return _upstream_error(status, raw)
        return 200, _safe_completion(payload, c.route.model)

    def chat_stream(self, run_bearer: str | None, body: Any) -> tuple[int, dict[str, Any]] | Iterator[bytes]:
        """The same call as :meth:`chat` (same checks, same request cleaning, same billing), with the reply's
        text passed to the child as it arrives: OpenAI-style SSE (``data: {"choices": [{"delta":
        {"content": ...}}]}`` ... a last chunk with ``finish_reason`` and ``usage``, then ``data: [DONE]``).

        Only a Gemini provider with ``gemini_stream`` streams; otherwise the whole reply is one chunk. The cost
        is settled from the final usage once the upstream stream ends, exactly as for :meth:`chat`; a stream
        that breaks off is charged the reservation and ends with an ``error`` chunk. An error before any byte
        is an ordinary JSON reply (the first element of the tuple is the HTTP status)."""
        err, c = self._admit(run_bearer, body)
        if err is not None:
            return err
        p = self.config.provider
        if not (p.api == "gemini" and p.gemini_stream and self.stream_transport is not None):
            try:
                url, wire = self._upstream_request(c.req, dm_run=c.is_dm)
                try:
                    status, raw = self.transport(url, self._headers(), wire, p.timeout_s)
                except Exception:  # noqa: BLE001
                    status, raw = LOST_AFTER_SEND, b""
                payload = self._settle(c, status, raw)
            finally:
                self._release(c)
            if not (200 <= status < 300) or not isinstance(payload, dict):
                return _upstream_error(status, raw)
            done = _safe_completion(payload, c.route.model)
            return iter([_sse_delta(done["choices"][0]["message"]["content"]),
                         _sse_last(done["choices"][0]["finish_reason"], done.get("usage")), b"data: [DONE]\n\n"])
        url, wire = self._upstream_request(c.req, dm_run=c.is_dm)
        try:
            status, lines = self.stream_transport(url, self._headers(), wire, p.timeout_s)
        except Exception:  # noqa: BLE001 - may have been sent
            status, lines = LOST_AFTER_SEND, iter(())
        if not (200 <= status < 300):
            body = b""
            try:
                body = b"".join(lines) if status != LOST_AFTER_SEND else b""
                self._settle(c, status, body)
            finally:
                self._release(c)
            return _upstream_error(status, body)
        return self._relay(c, lines)

    # ---- the Master's tool turns (CoS 4983; dm_tools.py)

    def _clean_native(self, body: Any, *, dm_run: bool = False) -> tuple[dict[str, Any], int, str | None]:
        p = self.config.provider
        if not (dm_run and self.config.dm_tools and p.api == "gemini"):
            raise BadRequest(403, "Tools are not available on this run.")
        system, contents, tools, chars = dm_tools.clean_native(body)
        if chars > p.max_prompt_chars:
            raise BadRequest(413, "Prompt too long.")
        route, level = self._route(body)
        req_max = body.get("max_tokens", route.max_tokens)
        if isinstance(req_max, bool) or not isinstance(req_max, int) or req_max < 1:
            req_max = route.max_tokens
        out: dict[str, Any] = {"native": {"system": system, "contents": contents, "tools": tools},
                               "model": route.model, "max_tokens": min(int(req_max), route.max_tokens)}
        if level != "none":
            out["reasoning_effort"] = level
        temp = body.get("temperature")
        if temp is not None:
            if isinstance(temp, bool) or not isinstance(temp, (int, float)) or not math.isfinite(float(temp)) \
                    or not (0.0 <= float(temp) <= 1.0):
                raise BadRequest(400, "temperature must be a finite number in [0, 1].")
            out["temperature"] = float(temp)
        ck = body.get("call_kind")
        if ck is not None and (not isinstance(ck, str) or ck not in DM_CALL_KINDS):
            raise BadRequest(400, "call_kind must be one of writer, judge, rewrite, ending, ending_judge, parse.")
        return out, chars, ck

    @staticmethod
    def _native_chunks(raw: bytes, streamed: bool) -> list[dict[str, Any]]:
        text = raw.decode("utf-8", errors="replace") if raw else ""
        if not streamed:
            try:
                one = json.loads(text) if text else None
            except ValueError:
                return []
            return [one] if isinstance(one, dict) else []
        out = []
        for line in text.splitlines():
            if line.startswith("data:"):
                try:
                    ch = json.loads(line[5:].strip())
                except ValueError:
                    continue
                if isinstance(ch, dict):
                    out.append(ch)
        return out

    @staticmethod
    def _cand(ch: dict[str, Any]) -> dict[str, Any]:
        cands = ch.get("candidates")
        return cands[0] if isinstance(cands, list) and cands and isinstance(cands[0], dict) else {}

    @staticmethod
    def _usage_meta(usage: tuple[int, int, int, float] | None) -> dict[str, int]:
        if not usage:
            return {}
        prompt, output, cached, _ = usage
        return {"promptTokenCount": prompt, "candidatesTokenCount": output, "cachedContentTokenCount": cached,
                "totalTokenCount": prompt + output}

    def generate(self, run_bearer: str | None, body: Any) -> tuple[int, dict[str, Any]]:
        """One Master turn in Gemini's own shape, tools allowed by exact name (dm_tools). Same checks,
        reservation and billing as :meth:`chat`."""
        err, c = self._admit(run_bearer, body, clean=self._clean_native)
        if err is not None:
            return err
        p = self.config.provider
        try:
            url, wire = self._upstream_request(c.req, dm_run=c.is_dm)
            try:
                status, raw = self.transport(url, self._headers(), wire, p.timeout_s)
            except Exception:  # noqa: BLE001
                status, raw = LOST_AFTER_SEND, b""
            payload, usage = self._settle_usage(c, status, raw)
        finally:
            self._release(c)
        if not (200 <= status < 300) or not isinstance(payload, dict):
            return _upstream_error(status, raw)
        parts: list[dict[str, Any]] = []
        finish = None
        try:
            for ch in self._native_chunks(raw, p.gemini_stream):
                cand = self._cand(ch)
                parts.extend(dm_tools.reply_parts(cand.get("content")))
                finish = cand.get("finishReason") or finish
        except ValueError:
            return 502, {"error": "The model called a tool that isn't allowed."}
        return 200, {"candidates": [{"content": {"role": "model", "parts": _merge_text(parts)},
                                     "finishReason": finish or "STOP"}],
                     "usageMetadata": self._usage_meta(usage), "modelVersion": c.route.model}

    def generate_stream(self, run_bearer: str | None, body: Any) -> tuple[int, dict[str, Any]] | Iterator[bytes]:
        """:meth:`generate`, passed on as Gemini SSE chunks as they arrive; the last carries
        finishReason and usageMetadata; then ``data: [DONE]``. Billing as :meth:`chat_stream`."""
        err, c = self._admit(run_bearer, body, clean=self._clean_native)
        if err is not None:
            return err
        p = self.config.provider
        if not (p.gemini_stream and self.stream_transport is not None):
            self._release(c)
            # keep it simple: without provider streaming, answer as one chunk through generate's path
            st, out = self.generate(run_bearer, body)
            if st != 200:
                return st, out
            return iter([_sse_json(out), b"data: [DONE]\n\n"])
        url, wire = self._upstream_request(c.req, dm_run=c.is_dm)
        try:
            status, lines = self.stream_transport(url, self._headers(), wire, p.timeout_s)
        except Exception:  # noqa: BLE001
            status, lines = LOST_AFTER_SEND, iter(())
        if not (200 <= status < 300):
            body = b""
            try:
                body = b"".join(lines) if status != LOST_AFTER_SEND else b""
                self._settle(c, status, body)
            finally:
                self._release(c)
            return _upstream_error(status, body)
        return self._relay_native(c, lines)

    def _relay_native(self, c: "_Call", lines: Iterator[bytes]) -> Iterator[bytes]:
        raw: list[bytes] = []
        broken = refused = False
        finish = None
        try:
            try:
                for line in lines:
                    raw.append(line)
                    if not line.startswith(b"data:"):
                        continue
                    try:
                        ch = json.loads(line[5:].strip() or b"null")
                    except ValueError:
                        continue
                    cand = self._cand(ch) if isinstance(ch, dict) else {}
                    finish = cand.get("finishReason") or finish
                    try:
                        parts = dm_tools.reply_parts(cand.get("content"))
                    except ValueError:
                        refused = True
                        continue  # read the rest so the final usage is billed; pass nothing more on
                    if parts and not refused:
                        yield _sse_json({"candidates": [{"content": {"role": "model", "parts": parts}}]})
            except GeneratorExit:
                broken = True
                raise
            except Exception:  # noqa: BLE001
                broken = True
        finally:
            payload, usage = self._settle_usage(c, LOST_AFTER_SEND if broken else 200, b"".join(raw))
            self._release(c)
        if broken or refused or not isinstance(payload, dict):
            yield _sse_json({"error": {"message": "The model called a tool that isn't allowed." if refused
                                       else "Model provider error."}})
            return
        yield _sse_json({"candidates": [{"content": {"role": "model", "parts": []}, "finishReason": finish or "STOP"}],
                         "usageMetadata": self._usage_meta(usage)})
        yield b"data: [DONE]\n\n"

    def _relay(self, c: "_Call", lines: Iterator[bytes]) -> Iterator[bytes]:
        raw: list[bytes] = []
        broken = False
        try:
            try:
                for line in lines:
                    raw.append(line)
                    text = _sse_text(line)
                    if text:
                        yield _sse_delta(text)
            except GeneratorExit:  # the child went away: settle what the provider may bill, below
                broken = True
                raise
            except Exception:  # noqa: BLE001 - the stream broke off after send
                broken = True
        finally:
            payload = self._settle(c, LOST_AFTER_SEND if broken else 200, b"".join(raw))
            self._release(c)
        if broken or not isinstance(payload, dict):
            yield _sse_json({"error": {"message": "Model provider error."}})
            return
        done = _safe_completion(payload, c.route.model)
        yield _sse_last(done["choices"][0]["finish_reason"], done.get("usage"))
        yield b"data: [DONE]\n\n"


def _safe_completion(payload: dict[str, Any], model: str) -> dict[str, Any]:
    """Only the fields an OpenAI-compatible client needs; nothing provider-specific leaks back to the child."""
    choices = []
    for i, ch in enumerate(payload.get("choices") or []):
        if not isinstance(ch, dict) or i >= 8:
            continue
        msg = ch.get("message") if isinstance(ch.get("message"), dict) else {}
        content = msg.get("content") if isinstance(msg.get("content"), str) else ""
        choices.append({
            "index": i,
            "message": {"role": "assistant", "content": content},
            "finish_reason": ch.get("finish_reason") if isinstance(ch.get("finish_reason"), str) else None,
        })
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    return {
        "id": str(payload.get("id") or "")[:128],
        "object": "chat.completion",
        "model": model,
        "choices": choices,
        "usage": {k: usage[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                  if isinstance(usage.get(k), int)},
    }
