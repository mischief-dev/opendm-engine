"""Gemini 4 Neon narrator for the AI DM table (`--narrator llm`, #253).

Template lines are always written first, under the game lock, exactly as in `offline`.
`DMGame` then hands this module one `Job` per human viewer per commit, after it has released
the lock. Daemon workers call the model and, if a reply passes every guard, replace the text
of lines that viewer already has (same `request_id`, `source: "llm"`, `rev` 0 -> 1). So:

- no response waits on the model, and no model call runs under the game lock;
- a failure of any kind leaves the template line;
- nothing here reads or writes game state, the trace or the digest.

Only `gemini-4-neon` on Google's own endpoint can be called. The key comes from
`GEMINI_API_KEY` and goes only into the request header. Logs hold fixed reason codes, counts,
latency and token counts: never a prompt, model text, response body or key.
"""

from __future__ import annotations

import copy
import http.client
import math
import os
import re
import sys
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Any, Callable

from srd2024.arena.agents import (
    GeminiDriver,
    HttpTransport,
    ProviderUnavailable,
    RetryableLLMError,
    _reject_control_chars_in_secret,
    scrub_secrets,
)
from srd2024.arena.budget import PRICES_PER_MTOK, MatchMeter

from . import scene as sc
from .narration import ViewerChronicle, ViewNames, _choice_key, build_request, clean_text, narrate_request, wrap_line

NARRATOR_MODEL = "gemini-4-neon"
NARRATOR_SPEC = f"gemini:{NARRATOR_MODEL}"
KEY_ENV = "GEMINI_API_KEY"
ENDPOINT = f"https://generativelanguage.googleapis.com/v1beta/models/{NARRATOR_MODEL}:generateContent"
DEFAULT_TIMEOUT_S = 20.0
MAX_TIMEOUT_S = 60.0
DEFAULT_BUDGET_USD = 1.0
MAX_BUDGET_USD = 20.0
MAX_OUTPUT_TOKENS = 2048  # includes thinking; a reply that hits it is refused, not shown cut off
WORKERS = 3
QUEUE_MAX = 2  # pending jobs per viewer
MAX_FAILURES = 3

# ===========================================================================
# UNVERIFIED against the live API. These are the only generation settings the narrator adds.
# `bin/srd-dm-narrator-smoke --probe` tries the candidates in THINKING_CANDIDATES and reports
# which ones the API accepts and how many thinking tokens each uses. Set THINKING_CONFIG to the
# lowest accepted one. If the API rejects these settings, calls fail with `bad_request` and the
# template lines stay: the narrator never tries another setting by itself.
THINKING_CONFIG: dict[str, Any] = {"thinkingLevel": "minimal"}
THINKING_CANDIDATES: tuple[dict[str, Any], ...] = ({"thinkingBudget": 0}, {"thinkingLevel": "minimal"}, {"thinkingLevel": "low"})
RESPONSE_MIME_TYPE = "application/json"
# ===========================================================================

_TRIP_NOW = frozenset({"quota", "auth", "budget", "endpoint", "redirect"})
_RETRY = frozenset({"http_5xx", "network"})
_NOT_BILLED = frozenset({"quota", "auth", "bad_request", "redirect"})  # refused before any work
_HTTP_RE = re.compile(r"LLM HTTP (\d{3})")


class NarratorConfigError(ValueError):
    """A refused setting. The message never contains the value."""


def check_config(*, spec: Any = None, timeout_s: Any = None, budget_usd: Any = None, scene_context: Any = None) -> dict[str, Any]:
    """Validated settings for `LiveNarrator`. Raises `NarratorConfigError`, never echoing a value."""
    if spec not in (None, NARRATOR_SPEC):
        raise NarratorConfigError(f"the AI DM narrator model must be {NARRATOR_SPEC}.")
    timeout = DEFAULT_TIMEOUT_S if timeout_s is None else float(timeout_s)
    if not (math.isfinite(timeout) and 1 <= timeout <= MAX_TIMEOUT_S):
        raise NarratorConfigError(f"--narrator-timeout-s must be from 1 to {MAX_TIMEOUT_S:.0f}.")
    budget = DEFAULT_BUDGET_USD if budget_usd is None else float(budget_usd)
    if not (math.isfinite(budget) and 0 < budget <= MAX_BUDGET_USD):
        raise NarratorConfigError(f"--narrator-budget-usd must be above 0 and at most {MAX_BUDGET_USD:.0f}.")
    context = "dm" if scene_context is None else scene_context
    if context not in sc.SCENE_CONTEXTS:
        raise NarratorConfigError("--scene-context must be dm or public.")
    return {"timeout_s": timeout, "budget_usd": budget, "scene_context": context}


def check_key() -> None:
    key = os.environ.get(KEY_ENV, "").strip()
    if not key:
        raise NarratorConfigError(f"--narrator llm needs ${KEY_ENV} in the environment.")
    try:
        _reject_control_chars_in_secret(key)
    except RuntimeError:
        raise NarratorConfigError(f"${KEY_ENV} is not a usable key.") from None


class NarrationGeminiDriver(GeminiDriver):
    """`GeminiDriver`'s request, response and usage code with narration-sized limits. The Arena
    never builds this class, so its own limits don't change. It skips `decide()` and its
    retries: `LiveNarrator` makes each call, under its own deadline."""

    def __init__(self, *, http_transport: HttpTransport | None = None) -> None:
        super().__init__(NARRATOR_MODEL, http_transport=http_transport)
        self.thinking = dict(THINKING_CONFIG)  # only the smoke script's probe ever changes this

    def request(self, system: str, user: str, *, temperature: float) -> tuple[str, dict[str, str], dict[str, Any]]:
        url, headers, payload = self._build_request(system, user)
        if url != ENDPOINT:
            raise NarratorConfigError("refused endpoint")
        payload["generationConfig"] = {
            "temperature": temperature,
            "maxOutputTokens": MAX_OUTPUT_TOKENS,
            "thinkingConfig": dict(self.thinking),
            "responseMimeType": RESPONSE_MIME_TYPE,
        }
        return url, headers, payload

    def send(self, url: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        """One attempt. The default transport refuses redirects and ignores proxies."""
        if url != ENDPOINT:
            raise NarratorConfigError("refused endpoint")
        return self._transport(url, headers, payload, timeout_s)

    def read(self, response: Any) -> tuple[str, dict[str, Any]]:
        """`(text, usage)`. Raises unless the reply finished normally."""
        text, usage = self._parse_response(response)
        u = response.get("usageMetadata") or {}
        # Thinking is billed as output even if it's reported only inside the total.
        usage["billable_output_tokens"] = max(usage["billable_output_tokens"], usage["total_tokens"] - usage["prompt_tokens"])
        if usage["prompt_tokens"] <= 0 or usage["billable_output_tokens"] <= 0 or not u:
            usage["usage_reported"] = False  # a real reply can't cost nothing
        usage["finished"] = response["candidates"][0].get("finishReason") == "STOP"
        return text, usage


def reason_for(exc: BaseException) -> str:
    """A fixed reason code for a failed call. Nothing from the exception's text is kept."""
    if isinstance(exc, NarratorConfigError):
        return "endpoint"
    if isinstance(exc, ProviderUnavailable):
        return "quota" if exc.reason == "out_of_credits" else "auth"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, (OSError, http.client.HTTPException)):
        return "network"
    text = str(exc)
    found = _HTTP_RE.fullmatch(text)
    if found:
        code = int(found.group(1))
        if code in (402, 429):
            return "quota"
        if code in (401, 403):
            return "auth"
        return "http_5xx" if code >= 500 else "timeout" if code == 408 else "bad_request"
    if text == "LLM redirect refused.":
        return "redirect"
    if isinstance(exc, RetryableLLMError):
        return "timeout" if exc.billed else "network"
    return "auth" if text == "LLM API key was rejected." else "bad_response"


class SpendCap:
    """A session spend cap that concurrent calls can't overshoot: each call reserves its worst
    case first, and is then charged its real usage (or the whole reservation)."""

    def __init__(self, limit_usd: float) -> None:
        self.limit_usd = limit_usd
        self._meter = MatchMeter(PRICES_PER_MTOK[NARRATOR_MODEL], limit_usd)
        self._reserved = 0.0
        self._lock = threading.Lock()

    @property
    def spent_usd(self) -> float:
        with self._lock:
            return self._meter.spent_usd

    def reserve(self, payload: dict[str, Any]) -> tuple[float, str]:
        """`(reservation, "")`, or a reason. `budget`: the cap is reached. `budget_busy`: it
        only doesn't fit beside calls still in flight."""
        with self._lock:
            bound = self._meter.call_bound_usd(payload, MAX_OUTPUT_TOKENS)
            if self._meter.spent_usd + bound > self.limit_usd:
                return 0.0, "budget"
            if self._meter.spent_usd + self._reserved + bound > self.limit_usd:
                return 0.0, "budget_busy"
            self._reserved += bound
            return bound, ""

    def settle(self, bound: float, usage: dict[str, Any] | None, *, billed: bool = True) -> None:
        with self._lock:
            self._reserved = max(0.0, self._reserved - bound)
            if billed:
                self._meter.charge_usage(usage, bound)  # no usage, or bad usage, costs the whole bound


@dataclass
class Job:
    """One viewer's model work for one commit, deep-copied under the game lock."""

    viewer: str
    apply: Callable[[str, dict[str, str]], int]
    lines: list[dict[str, Any]] = field(default_factory=list)  # {request_id, template, facts}
    names: set[str] = field(default_factory=set)
    labels: set[str] = field(default_factory=set)
    prior: list[str] = field(default_factory=list)
    guard: sc.Guard | None = None
    scenes: list[sc.SceneTask] = field(default_factory=list)
    ending: sc.SceneTask | None = None  # the epilogue. Only `final_job` ever sends it (#257)


def final_job(job: Job, apply: Callable[[str, dict[str, str]], int]) -> Job | None:
    """The one job for a commit that ended the run: this viewer's epilogue, and nothing else."""
    return Job(job.viewer, apply, scenes=[job.ending]) if job.ending else None


class LiveChronicle(ViewerChronicle):
    """A seat's Chronicle whose lines the model may replace once each.

    It also gives the seat a line for its own first entry to a room. The engine's `scene_enter`
    is sent once per room, so a seat that enters after another seat has no line of its own.
    That plain line comes from the seat's own `PlayerView.room_id` and has a stable
    `request_id`. It's narration only, like every line here."""

    def __init__(self, viewer: str) -> None:
        super().__init__(viewer)
        self.rev = 0  # goes up by one for every replaced line
        self.prior: list[str] = []
        self.entries: dict[str, str] = {}  # room id -> request_id of this seat's own entry line
        self.opening: str | None = None  # request_id of the opening line
        self.ending: str | None = None  # request_id of the resolution line
        self.scene: tuple[str, str] | None = None  # (room id, request_id) to write after this add
        self.room_names: dict[str, str] = {}
        self.choice_text: set[str] = set()  # prompts and option labels this seat was shown
        self._asked: set[str] = set()  # rooms whose scene was already asked for; never again

    def add(self, view: dict[str, Any], hooks: list[dict[str, Any]], events: list[dict[str, Any]] = ()) -> list[dict[str, Any]]:  # type: ignore[assignment]
        self.scene, self.prior = None, [w["line"]["text"] for w in self.lines[-sc.PRIOR_LINES :]]
        new = super().add(view, hooks, events)
        names = ViewNames(view)
        for rid, req in self.requests.items():
            f = req["facts"]
            if req["hook"] == "choice_prompt":
                shown = sc.safe_facts(req, names)
                self.choice_text |= {t for t in (shown.get("prompt", ""), *shown.get("options", [])) if t}
            room = f.get("room_id")
            if req["hook"] != "scene_enter" or not isinstance(room, str):
                continue
            self.room_names.setdefault(room, clean_text(f.get("room_name"), 60))
            by = f.get("entered_by")
            if f.get("how") in ("start", "enter") and isinstance(by, list) and self.viewer in by:
                self.entries.setdefault(room, rid)
                if f["how"] == "start":
                    self.opening = rid
        here, last = view.get("room_id"), view.get("event_id")
        if isinstance(here, str) and here in names.rooms and isinstance(last, int) and last > 0:
            if here not in self.entries:
                entry = self._entry_line(here, last, names)
                new.append(copy.deepcopy(entry))
                self._keep([entry])
                self.entries[here] = entry["line"]["request_id"]
            if here not in self._asked:
                self._asked.add(here)
                self.scene = (here, self.entries[here])
        return new

    def _entry_line(self, room: str, event_id: int, names: ViewNames) -> dict[str, Any]:
        facts = {"room_id": room, "room_name": self.room_names.get(room, ""), "entered_by": [self.viewer], "how": "enter"}
        req = build_request({"hook": "scene_enter", "event_id": event_id, "payload": facts}, self.viewer)
        line = narrate_request({**req, "request_id": f"{self.viewer}:entry:{room}"}, names)
        name = self.room_names.get(room, "")
        the = name if name.lower().startswith(("the ", "a ", "an ")) else f"the {name}"
        line["text"] = clean_text(f"You enter {the}." if name else "You enter a new area.")
        return wrap_line(line, "scene_enter", names)

    def replace(self, texts: dict[str, str]) -> int:
        """Replace each named line once, in place. It never adds a line. Returns how many changed."""
        changed = 0
        for w in self.lines:
            line = w["line"]
            if line["rev"] == 0 and line["request_id"] in texts:
                line.update(text=texts[line["request_id"]], source="llm", rev=1)
                changed += 1
        self.rev += changed
        return changed


class LiveNarrator:
    """Model calls, guards, spend cap, breaker and worker pool for one session."""

    def __init__(
        self,
        module: dict[str, Any],
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        budget_usd: float = DEFAULT_BUDGET_USD,
        scene_context: str = "dm",
        http_transport: HttpTransport | None = None,
    ) -> None:
        self.module = module
        self.timeout_s = timeout_s
        self.scene_context = scene_context
        self.driver = NarrationGeminiDriver(http_transport=http_transport)
        self.spend = SpendCap(budget_usd)
        self.strings = sc.ModuleStrings(module)
        self.offline_reason = ""  # set once, when the breaker trips
        self.stats: dict[str, Counter[str]] = {k: Counter() for k in ("calls", "fallback_lines", "lines", "judge", "tokens")}
        self.latency_ms: list[int] = []
        self._failures = 0
        self._closed = False
        self._queues: dict[str, deque[Job]] = {}
        self._busy: set[str] = set()
        self._threads: list[threading.Thread] = []
        self._cv = threading.Condition()  # queues and workers
        self._stat_lock = threading.Lock()  # breaker and stats
        # Held by the thread that makes the HTTP call until it really ends, even after its
        # deadline, so a stuck call still counts toward both limits.
        self._slots = threading.Semaphore(WORKERS)
        self._flights: dict[str, threading.Lock] = {}

    # -- snapshot (the caller holds the game lock; nothing here waits or does I/O) -----------

    def stage(self, job: Job, view: dict[str, Any], book: LiveChronicle, new: list[dict[str, Any]], hooks: Any, party: list[dict[str, str]]) -> None:
        """Add one `LiveChronicle.add`'s work to this commit's job. `hooks` (every hook so far,
        DM scope) is used only to find arc reasons for the guard."""
        names, reasons = ViewNames(view), self.strings.reasons(hooks)
        rooms = {n for r, n in book.room_names.items() if r in names.rooms and n}
        if not job.lines and not job.scenes:
            job.prior = list(book.prior)
        job.names |= set(sc.public_names(names))
        job.labels |= book.choice_text
        own = set(book.entries.values())  # only scene text may replace these
        for w in new:
            rid = w["line"]["request_id"]
            if w["beat"] in sc.TEMPLATE_ONLY or rid in own or rid not in book.requests:
                continue
            job.lines.append({"request_id": rid, "template": w["line"]["text"], "facts": sc.safe_facts(book.requests[rid], names)})
        job.guard = sc.Guard(self.strings, job.names | job.labels | rooms, reasons)
        for w in new:
            rid, req = w["line"]["request_id"], book.requests.get(w["line"]["request_id"])
            if req is None or req["hook"] != "resolution" or book.ending is not None:
                continue
            book.ending = rid  # once per seat
            facts = req["facts"]
            chosen = facts.get("summary_facts") if isinstance(facts.get("summary_facts"), dict) else {}
            label = book._labels.get(_choice_key(chosen.get("choice_id"), chosen.get("option_id")), "")
            prior = [x["line"]["text"] for x in book.lines if x["line"]["request_id"] != rid]
            writer, judge = sc.ending_payloads(facts, view, self.module, label=label, prior=prior, context=self.scene_context)
            job.ending = sc.SceneTask(rid, w["line"]["text"], writer, judge, job.guard, ending=True)
        if book.scene is None:
            return
        room, rid = book.scene
        opening = rid == book.opening
        visible = sc.visible_scene(view, self.module, room, book.room_names.get(room, ""))
        labels = {*visible["exits"], *(o["name"] for o in visible["objects"]), visible["room_name"], visible["module_title"]}
        creatures = {*names.party.values(), *names.tokens.values()}
        job.scenes.append(
            sc.SceneTask(
                request_id=rid,
                template=next((w["line"]["text"] for w in book.lines if w["line"]["request_id"] == rid), ""),
                writer=sc.writer_payload(visible, self.module, room, opening=opening, context=self.scene_context, party=party),
                judge=sc.judge_payload(view, self.module, room, visible) if self.scene_context == "dm" else None,
                guard=sc.Guard(self.strings, labels | creatures, reasons),
            )
        )

    # -- queue (the caller must NOT hold the game lock) --------------------------------------

    def enqueue(self, job: Job) -> bool:
        """Queue a job without waiting. False if it was dropped (its lines keep the template)."""
        n = len(job.lines) + len(job.scenes)
        if not n:
            return False
        with self._cv:
            if self._closed or self.offline_reason:
                return False
            queue = self._queues.setdefault(job.viewer, deque())
            final = any(t.ending for t in job.scenes)
            stale = [len(j.lines) + len(j.scenes) for j in queue] if final else []
            if final:  # the run is over, so this viewer's waiting jobs could no longer change anything
                queue.clear()
            if len(queue) < QUEUE_MAX:
                queue.append(job)
                if len(self._threads) < WORKERS:
                    worker = threading.Thread(target=self._work, name="dm-narrator", daemon=True)
                    self._threads.append(worker)
                    worker.start()
                self._cv.notify()
                n = 0
        if stale:
            self._fallback("late", sum(stale))
        if n:
            self._fallback("overflow", n)
        return not n

    def close(self) -> None:
        """Stop without waiting for a call in flight. Its result is dropped. Every thread is a daemon."""
        with self._cv:
            self._closed = True
            self._queues.clear()
            self._cv.notify_all()

    def wait_idle(self, timeout_s: float) -> bool:
        """For tests and the smoke script only. The game never waits."""
        with self._cv:
            return self._cv.wait_for(lambda: not self._busy and not any(self._queues.values()), timeout_s)

    def _next(self) -> Job | None:
        viewer = next((v for v, q in self._queues.items() if q and v not in self._busy), None)
        if viewer is None:
            return None
        queue = self._queues.pop(viewer)
        job = queue.popleft()
        self._queues[viewer] = queue  # moved to the end, so every viewer gets a turn
        self._busy.add(viewer)
        return job

    def _work(self) -> None:
        while True:
            with self._cv:
                job = None
                while not self._closed and (job := self._next()) is None:
                    self._cv.wait()
                if job is None:
                    return
            try:
                self._run(job)
            except Exception:  # noqa: BLE001 - a worker must never die or print a message it didn't write
                self._result("internal")
            finally:
                with self._cv:
                    self._busy.discard(job.viewer)
                    self._cv.notify_all()

    # -- jobs --------------------------------------------------------------------------------

    def _live(self) -> bool:
        return not self._closed and not self.offline_reason

    def _secrets(self) -> list[str]:
        return [k for k in (os.environ.get(KEY_ENV, "").strip(),) if k]

    def _apply(self, job: Job, kind: str, texts: dict[str, str]) -> None:
        done = job.apply(job.viewer, texts) if texts and self._live() else 0
        with self._stat_lock:
            self.stats["lines"][kind] += done
        if len(texts) > done:
            self._fallback("late", len(texts) - done)

    def _run(self, job: Job) -> None:
        for task in job.scenes:
            self._scene(job, task)
        if job.lines:
            self._rewrite(job)

    def _rewrite(self, job: Job) -> None:
        payload = sc.rewrite_payload(job.lines, job.names, job.labels, job.prior)
        text, reason = self._call(job.viewer, "rewrite", sc.REWRITE_SYSTEM, payload, temperature=0.8)
        found = sc.parse_rewrites(text, [x["request_id"] for x in job.lines]) if not reason else None
        if not reason and found is None:
            reason = "bad_response"
        if reason or found is None or job.guard is None:
            self._fallback(reason, len(job.lines))
            return self._result(reason)
        good: dict[str, str] = {}
        for x in job.lines:
            rid = x["request_id"]
            clean, why = "", "missing"
            if rid in found:
                clean, why = job.guard.check(found[rid], cap=sc.REWRITE_MAX, template=x["template"], facts=x["facts"], secrets=self._secrets())
            if why:
                self._fallback(why, 1)
            else:
                good[rid] = clean
        self._result("" if good else "rejected")
        self._apply(job, "rewrite", good)

    def _scene(self, job: Job, task: sc.SceneTask) -> None:
        kind = "ending" if task.ending else "scene"
        writer, judge = (sc.ENDING_SYSTEM, sc.ENDING_JUDGE_SYSTEM) if task.ending else (sc.WRITER_SYSTEM, sc.JUDGE_SYSTEM)
        text, reason = self._call(job.viewer, "ending" if task.ending else "writer", writer, task.writer, temperature=0.8)
        draft = sc.parse_scene(text) if not reason else None
        if not reason and draft is None:
            reason = "bad_response"
        clean = ""
        if not reason:
            clean, reason = task.guard.check(draft, cap=sc.SCENE_MAX, template=task.template, scene=not task.ending, secrets=self._secrets())
        if reason:
            self._fallback(reason, 1)
            return self._result(reason)
        self._result("")
        if task.judge is not None:
            verdict, reason = self._call(job.viewer, "judge", judge, {**task.judge, "candidate": clean}, temperature=0.0)
            if reason:
                self._count("judge", reason)
                self._fallback(reason, 1)
                return self._result(reason)
            cleared = sc.judge_clears(verdict)
            answer = sc.parse_json(verdict)
            refused = isinstance(answer, dict) and set(answer) == {"reveals"} and answer["reveals"] is True
            self._count("judge", "clear" if cleared else "reveals" if refused else "bad_response")
            self._result("" if cleared or refused else "bad_response")
            if not cleared:
                return self._fallback("judge_reveals" if refused else "judge_bad_response", 1)
        self._apply(job, kind, {task.request_id: clean})

    # -- calls -------------------------------------------------------------------------------

    def _call(self, viewer: str, kind: str, system: str, data: dict[str, Any], *, temperature: float) -> tuple[str, str]:
        """`(text, "")` or `("", reason)`. At most two attempts, inside one overall deadline."""
        start = time.monotonic()
        deadline = start + self.timeout_s
        text, reason, usage = "", "", {}
        for _ in range(2):
            text, reason, usage = self._attempt(viewer, system, data, temperature, deadline)
            if reason not in _RETRY or time.monotonic() >= deadline:
                break
        ms = int((time.monotonic() - start) * 1000)
        tokens = {"in": int(usage.get("prompt_tokens", 0)), "out": int(usage.get("billable_output_tokens", 0)), "thinking": int(usage.get("reasoning_tokens", 0))}
        with self._stat_lock:
            self.stats["calls"][f"{kind}:{reason or 'ok'}"] += 1
            self.stats["tokens"].update(tokens)
            if reason not in ("offline", "budget", "budget_busy"):
                self.latency_ms.append(ms)
        self._log(f"call kind={kind} result={reason or 'ok'} ms={ms} tokens_in={tokens['in']} tokens_out={tokens['out']}")
        return text, reason

    def _attempt(self, viewer: str, system: str, data: dict[str, Any], temperature: float, deadline: float) -> tuple[str, str, dict[str, Any]]:
        if not self._live():
            return "", "offline", {}
        try:
            url, headers, payload = self.driver.request(system, sc.prompt_json(data), temperature=temperature)
        except Exception as exc:  # noqa: BLE001 - reduced to a reason code
            return "", reason_for(exc), {}
        with self._cv:
            flight = self._flights.setdefault(viewer, threading.Lock())
        if not flight.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return "", "timeout", {}
        if not self._slots.acquire(timeout=max(0.0, deadline - time.monotonic())):
            flight.release()
            return "", "timeout", {}
        bound, refused = self.spend.reserve(payload) if self._live() else (0.0, "offline")
        left = deadline - time.monotonic()
        if not refused and left <= 0:
            self.spend.settle(bound, None, billed=False)
            refused = "timeout"
        if refused:
            self._slots.release()
            flight.release()
            return "", refused, {}
        box: dict[str, Any] = {}
        done = threading.Event()

        def send() -> None:
            try:
                box["response"] = self.driver.send(url, headers, payload, left)
            except BaseException as exc:  # noqa: BLE001 - reduced to a reason code, never shown
                box["reason"] = reason_for(exc)
            finally:
                self._slots.release()
                flight.release()
                done.set()

        # The transport's timeout is per socket read, so a slow trickle could outlast it. This
        # thread is what enforces the overall deadline.
        try:
            threading.Thread(target=send, name="dm-narrator-call", daemon=True).start()
        except RuntimeError:
            self._slots.release()
            flight.release()
            self.spend.settle(bound, None, billed=False)
            return "", "internal", {}
        if not done.wait(left):
            self.spend.settle(bound, None)
            return "", "timeout", {}
        if "reason" in box:
            self.spend.settle(bound, None, billed=box["reason"] not in _NOT_BILLED)
            return "", box["reason"], {}
        try:
            text, usage = self.driver.read(box["response"])
        except Exception:  # noqa: BLE001 - an unreadable reply costs its whole reservation
            self.spend.settle(bound, None)
            return "", "bad_response", {}
        self.spend.settle(bound, usage)
        return (text, "", usage) if usage["finished"] else ("", "truncated", usage)

    # -- breaker, stats and logs -------------------------------------------------------------

    def _result(self, reason: str) -> None:
        """Count one call's outcome. `""` is a success. Trips the breaker at most once."""
        if reason in ("offline", "budget_busy"):
            return
        with self._stat_lock:
            self._failures = self._failures + 1 if reason else 0
            if self.offline_reason or not (reason in _TRIP_NOW or self._failures >= MAX_FAILURES):
                return
            self.offline_reason = reason if reason in _TRIP_NOW else f"failures:{reason}"
        with self._cv:
            self._queues.clear()
            self._cv.notify_all()
        self._log(f"offline for the rest of the game, reason={self.offline_reason}")

    def _count(self, stat: str, key: str) -> None:
        with self._stat_lock:
            self.stats[stat][key] += 1

    def _fallback(self, reason: str, lines: int) -> None:
        with self._stat_lock:
            self.stats["fallback_lines"][reason] += lines
        self._log(f"template kept, reason={reason} lines={lines}")

    def _log(self, text: str) -> None:
        try:
            print(f"srd-web: DM narrator: {scrub_secrets(text, self._secrets())}", file=sys.stderr, flush=True)
        except Exception:  # noqa: BLE001 - stderr may be gone at shutdown
            pass


__all__ = [
    "ENDPOINT",
    "Job",
    "KEY_ENV",
    "LiveChronicle",
    "LiveNarrator",
    "NARRATOR_SPEC",
    "NarrationGeminiDriver",
    "NarratorConfigError",
    "SpendCap",
    "THINKING_CANDIDATES",
    "THINKING_CONFIG",
    "check_config",
    "check_key",
    "final_job",
    "reason_for",
]
