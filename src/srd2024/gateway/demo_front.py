"""The opendm.dev demo front (CoS 4935 D2): the HTTP side of opendm's demo API (v1, opendm
docs/demo-api.md), in front of one session process (``python -m opendm.demo.child``).

- Only the Worker may call it: every request carries a principal signed with a shared secret
  (below). Unsigned, stale, badly signed or replayed requests get 401.
- One session at a time (the single-session claim) and at most ``session_cap`` per run; once
  the run's deadline passes (demo_limits.RunState) everything is 503, also after a restart.
- SSE is passed through as the session emits it, event by event; the first byte (an SSE comment)
  goes out at once, so the client sees the stream open within a second even while the game is
  thinking. A new session's stream opens once its process has started (it answered ``state``),
  before the opening's model call.
- A session process that dies before it starts (CoS 5298: a missing save) is a 503, and its unit
  of ``session_cap`` is given back. Its stderr goes to the gateway's log, line by line, redacted.
- The limit backstop (demo_limits.Backstop) SIGTERMs the session process at its deadline; the
  session flushes its save to the outbox and emits ``limit`` and ``end``.

Signing (the Worker's side). Headers:

    X-Demo-Principal: <opaque id of the person, as the Worker knows them>
    X-Demo-Timestamp: <unix seconds>
    X-Demo-Nonce:     <random, unique per request, 16-128 chars of [A-Za-z0-9_-]>
    X-Demo-Signature: hex(HMAC-SHA256(secret, METHOD "\n" PATH "\n" TIMESTAMP "\n" NONCE "\n"
                                       PRINCIPAL "\n" hex(SHA256(body))))

The timestamp must be within ``SKEW_S`` of the gateway's clock; a nonce is accepted once.
The secret is read from a file (mode 600), never from argv.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import queue
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .demo_limits import Backstop, RunState, session_deadline
from .httputil import BadRequest, content_length

SKEW_S = 60
MAX_BODY = 16 * 1024
READ_TIMEOUT_S = 15.0
FIRST_EVENT_WAIT_S = 0.5
#: How long a new session process may take to start (imports, opening its save) before it answers ``state``.
STARTUP_WAIT_S = 30.0
#: opendm CoS 5673: after a session's ``end``, how long its process gets to exit once its stdin is
#: closed, and again after SIGTERM, before SIGKILL. Every exit is then waited on (no zombies).
END_GRACE_S = 10.0
#: opendm CoS 5691: the reasons the Worker may give when it ends a session (lifecycle limit kinds).
WORKER_END_REASONS = ("idle", "ceiling", "deadline", "limit")
#: A session process's stderr in the log: at most this many lines, each cut to MAX_STDERR_CHARS.
MAX_STDERR_LINES = 200
MAX_STDERR_CHARS = 500
_TIMESTAMP = re.compile(r"[0-9]{1,12}")
_NONCE = re.compile(r"[A-Za-z0-9_-]{16,128}")
_SESSION_PATH = re.compile(r"^/v1/sessions/([0-9a-f]{32})/(turns|state|end)$")
LIMIT_TYPES = ("turns", "wall_clock", "active_time")
ERRORS = {"bad_input": 400, "command_not_available": 400, "unauthorized": 401, "not_found": 404,
          "turn_in_flight": 409, "session_ended": 410, "unavailable": 503, "internal": 500}


def sign(secret: bytes, method: str, path: str, ts: str, nonce: str, principal: str, body: bytes) -> str:
    msg = "\n".join((method.upper(), path, ts, nonce, principal, hashlib.sha256(body).hexdigest()))
    return hmac.new(secret, msg.encode(), hashlib.sha256).hexdigest()


class Verifier:
    def __init__(self, secret: bytes, clock: Callable[[], float] = time.time) -> None:
        if len(secret) < 32:
            raise ValueError("the demo secret must be at least 32 bytes")
        self.secret, self.clock = secret, clock
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def principal(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> str | None:
        h = {k.lower(): v for k, v in headers.items()}
        p, ts, nonce, sig = (h.get(f"x-demo-{k}", "") for k in ("principal", "timestamp", "nonce", "signature"))
        if not (p and _TIMESTAMP.fullmatch(ts) and _NONCE.fullmatch(nonce) and sig):
            return None
        now = self.clock()
        if abs(now - int(ts)) > SKEW_S:
            return None
        if not hmac.compare_digest(sign(self.secret, method, path, ts, nonce, p, body), sig):
            return None
        with self._lock:
            for n, t in list(self._seen.items()):
                if t < now - 2 * SKEW_S:
                    del self._seen[n]
            if nonce in self._seen:
                return None
            self._seen[nonce] = now
        return p


@dataclass
class Reply:
    status: int
    json: dict[str, Any] | None = None
    stream: Iterator[bytes] | None = None  # SSE body


def _err(code: str, message: str) -> Reply:
    return Reply(ERRORS[code], {"error": {"code": code, "message": message}})


@dataclass
class _Session:
    sid: str
    principal: str
    proc: subprocess.Popen
    lines: "queue.Queue[dict[str, Any] | None]"
    backstop: Backstop | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    ended: bool = False
    lane: str = "demo"  # opendm CoS 6172 (B1): whose tester, broker cap and RunState it plays under


_SECRETISH_ENV = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.I)
_SECRET_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"),
    # key=value / key: value / "key": "value" for anything named like a credential
    re.compile(r"(?i)(\b[\w-]*(?:key|token|secret|password|passwd|authorization|credential)s?[\"']?\s*[:=]\s*[\"']?)"
               r"[^\s\"',;]+"),
    re.compile(r"()\b(?:sk-[A-Za-z0-9_-]{8,}|AIza[0-9A-Za-z_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,})"),
    re.compile(r"()\b[A-Za-z0-9_-]{32,}\b"),  # any long token-like run (keys, child keys, hashes)
)


def redact(line: str, secrets_: Sequence[str] = ()) -> str:
    """``line`` with credentials replaced by ``[redacted]``: every value in ``secrets_`` (the
    session's own environment secrets), then anything shaped like a key or token."""
    out = line
    for v in sorted((v for v in secrets_ if v and len(v) >= 8), key=len, reverse=True):
        out = out.replace(v, "[redacted]")
    for pat in _SECRET_PATTERNS:
        out = pat.sub(lambda m: m.group(1) + "[redacted]", out)
    return out


def _sse(obj: Mapping[str, Any]) -> bytes:
    return (f"id: {obj['id']}\nevent: {obj['event']}\n"
            f"data: {json.dumps(obj['data'], ensure_ascii=False)}\n\n").encode()


#: The child's broker game id (opendm.dm.llm.broker.BROKER_GAME_ENV): the session id, so its runs can be found.
GAME_ENV = "OPENDM_BROKER_GAME_ID"


class DemoFront:
    """``handle(method, path, headers, body) -> Reply``; serve it with :func:`make_server`."""

    def __init__(self, *, verifier: Verifier, run: RunState, child_argv: Sequence[str], save_dir: Path,
                 outbox: Path, module: str = "lamplighters-vault", character: str = "kaelen",
                 make_save: Callable[[Path], None] | None = None,
                 spend: Callable[[str], float | None] | None = None,
                 child_env: Callable[[str], Mapping[str, str]] | None = None,
                 on_spawn: Callable[[str, subprocess.Popen], None] | None = None,
                 log: Callable[[str], None] | None = None,
                 lane_env: Mapping[str, Callable[[str], Mapping[str, str]]] | None = None) -> None:
        self.verifier, self.run, self.child_argv = verifier, run, list(child_argv)
        self.save_dir, self.outbox, self.module, self.character = Path(save_dir), Path(outbox), module, character
        self.end_grace_s = END_GRACE_S
        self.make_save = make_save
        # CoS 5106/5117: what a session cost, by its id (the child's broker game_id), for the `end`
        # event's optional spent_usd. None, or no lookup: left out, and the Worker keeps the reservation.
        self.spend = spend
        # CoS 5198: in the gateway service, a session process's whole environment (with its own
        # broker key) comes from the gateway's ChildManager, which learns the process in on_spawn.
        # Unset (the standalone entrypoint, tests): this process's environment, as before.
        self.child_env, self.on_spawn = child_env, on_spawn
        # opendm CoS 6172 (B1): the lanes besides "demo" this front plays, each with its session
        # process environment (in the gateway: a broker key charged to that lane's own tester). The
        # Worker names one in the signed create body ("lane"); none named is the demo. RunState
        # (the demo run's deadline and session cap) is the demo lane's only: a paid game neither
        # claims a unit of it nor ends when the demo run is over.
        self.lane_env = dict(lane_env or {})
        # CoS 5298: where a session process's stderr goes (redacted); the gateway passes its own log.
        self.log = log or _stderr_line
        self._lock = threading.Lock()
        self.current: _Session | None = None

    # -- requests ----------------------------------------------------------------------
    def handle(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> Reply:
        if len(body) > MAX_BODY:
            return _err("bad_input", "request too large")
        principal = self.verifier.principal(method, path, headers, body)
        if principal is None:
            return _err("unauthorized", "not signed by the Worker")
        try:
            req = json.loads(body) if body else {}
        except ValueError:
            req = None
        create = method == "POST" and path == "/v1/sessions"
        m = None if create else _SESSION_PATH.match(path)
        s = self.current
        mine = m is not None and s is not None and s.sid == m.group(1) and s.principal == principal
        lane = (req.get("lane", "demo") if create and isinstance(req, dict)
                else s.lane if mine and s is not None else "demo")
        if lane == "demo" and not self.run.check():  # CoS 6172: the demo run's end is the demo lane's
            if s is not None and s.lane == "demo":
                self._stop_current()
            return _err("unavailable", "the demo is over")
        if req is None:
            return _err("bad_input", "body must be JSON")
        if not isinstance(req, dict):
            return _err("bad_input", "body must be a JSON object")
        if create:
            return self._create(principal, req)
        if not m:
            return _err("not_found", "no such route")
        sid, what = m.groups()
        if not mine or s is None:
            return _err("not_found", "no such session")
        if s.ended or s.proc.poll() is not None:
            return _err("session_ended", "the session has ended")
        if what == "turns" and method == "POST":
            return self._ask(s, {"op": "turn", "input": req.get("input")})
        if what == "end" and method == "POST":
            # opendm CoS 5691: the Worker says why when it ends a session itself (its sweep)
            why = req.get("reason") if isinstance(req, dict) else None
            return self._ask(s, {"op": "end", **({"reason": why} if why in WORKER_END_REASONS else {})})
        if what == "state" and method == "GET":
            return self._state(s)
        return _err("not_found", "no such route")

    def _create(self, principal: str, req: dict[str, Any]) -> Reply:
        lim = req.get("limit")
        lane = req.get("lane", "demo")
        if lane != "demo" and (not isinstance(lane, str) or lane not in self.lane_env):
            return _err("bad_input", "unknown lane")
        demo = lane == "demo"
        if req.get("module") != self.module or req.get("character") != self.character:
            return _err("bad_input", "unknown module or character")
        if (not isinstance(lim, dict) or lim.get("limit_type") not in LIMIT_TYPES
                or isinstance(lim.get("limit_value"), bool) or not isinstance(lim.get("limit_value"), int)
                or lim["limit_value"] <= 0):
            return _err("bad_input", "limit must be {limit_type, limit_value}")
        with self._lock:
            cur = self.current
            if cur is not None and not cur.ended and cur.proc.poll() is None:
                return _err("unavailable", "a session is already running")
            if demo and not self.run.claim():
                return _err("unavailable", "the demo is over")
            sid = uuid.uuid4().hex
            save = self.save_dir / f"{sid}.sqlite"
            if self.make_save:
                self.make_save(save)
            make_env = self.child_env if demo else self.lane_env[lane]
            env = {**(make_env(sid) if make_env else os.environ), GAME_ENV: sid}
            proc = subprocess.Popen(
                [*self.child_argv, "--save", str(save), "--outbox", str(self.outbox), "--session-id", sid,
                 "--limit", json.dumps({"limit_type": lim["limit_type"], "limit_value": lim["limit_value"]})],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
                env=env)
            if self.on_spawn:
                self.on_spawn(sid, proc)
            s = _Session(sid, principal, proc, queue.Queue(), lane=lane)
            secret_values = [v for k, v in env.items() if _SECRETISH_ENV.search(k)]
            threading.Thread(target=self._read, args=(s,), daemon=True).start()
            threading.Thread(target=self._read_stderr, args=(s, secret_values), daemon=True).start()
            if demo:
                s.backstop = Backstop(proc, session_deadline(lim, self.run, time.monotonic()),
                                      on_fire=lambda: self.run.check())
            elif lim["limit_type"] == "wall_clock":  # CoS 6172: its own limit only, never the demo run's
                s.backstop = Backstop(proc, time.monotonic() + float(lim["limit_value"]))
            self.current = s
            if not self._started(s):
                s.ended = True
                if proc.poll() is None:
                    proc.kill()
                if s.backstop:
                    s.backstop.cancel()
                if demo:
                    self.run.release()
                self.log(f"demo session {sid[:8]}: the session process didn't start "
                         f"(exit {proc.poll()})" + ("; session_cap unit returned" if demo else ""))
                return _err("unavailable", "the session could not start")
        return self._ask(s, {"op": "create"})

    def _started(self, s: _Session) -> bool:
        """CoS 5298: the new process answers ``state`` once it's up (its game built, its save open),
        before any model call. Any answer it finishes (``done``) without an error means it's up. False
        if it exits, answers with an error, or says nothing within STARTUP_WAIT_S."""
        self._send(s, {"op": "state"})
        deadline = time.monotonic() + STARTUP_WAIT_S
        ok = True
        while True:
            obj = self._next(s, max(0.0, deadline - time.monotonic()))
            if obj is None or obj.get("exited"):
                return False
            if "error" in obj:
                ok = False
            if "done" in obj:
                return ok

    def _state(self, s: _Session) -> Reply:
        with s.lock:
            self._send(s, {"op": "state"})
            out: dict[str, Any] | None = None
            for obj in self._until_done(s):
                if "state" in obj:
                    out = obj["state"]
                elif "error" in obj:
                    return _err(obj["error"]["code"], obj["error"]["message"])
        return Reply(200, out) if out is not None else _err("unavailable", "the session is gone")

    def _ask(self, s: _Session, req: dict[str, Any]) -> Reply:
        """Send one request; an error before any event is an HTTP error, otherwise SSE."""
        if not s.lock.acquire(blocking=False):
            return _err("turn_in_flight", "a turn is already being played")
        try:
            self._send(s, req)
            first = self._next(s, FIRST_EVENT_WAIT_S)
        except Exception:
            s.lock.release()
            raise
        if first is not None and "error" in first:
            for _ in self._until_done(s):
                pass
            s.lock.release()
            return _err(first["error"]["code"], first["error"]["message"])
        return Reply(200, stream=self._stream(s, first))

    def _stream(self, s: _Session, first: dict[str, Any] | None) -> Iterator[bytes]:
        def objs() -> Iterator[dict[str, Any]]:  # CoS 5298: one by one as they come, never the whole turn
            if first is not None:
                yield first
            yield from self._until_done(s, already_done=first is not None and "done" in first)

        try:
            yield b": open\n\n"
            for obj in objs():
                if "event" in obj:
                    if obj["event"] == "end":
                        s.ended = True
                        obj = self._with_spend(s, obj)
                    yield _sse(obj)
        finally:
            s.lock.release()
            if s.ended:  # CoS 5673: the session is over: its process goes, and is reaped
                threading.Thread(target=self._retire, args=(s,), daemon=True).start()

    def _retire(self, s: _Session) -> None:
        """opendm CoS 5673: after ``end`` the session process must exit. Close its stdin (the child
        exits at end of input), wait; then SIGTERM, wait; then SIGKILL. Each step waits on it, so it
        never lingers as a zombie (Infra Ops: sessions ac02c467, 883b0288 under gateway pid 172)."""
        try:
            if s.proc.stdin is not None:
                s.proc.stdin.close()
        except OSError:
            pass
        for step in ("exit", "terminate", "kill"):
            if step == "terminate":
                s.proc.terminate()
            elif step == "kill":
                s.proc.kill()
            try:
                s.proc.wait(timeout=self.end_grace_s if step != "kill" else None)
                if step != "exit":
                    how = "SIGTERM" if step == "terminate" else "SIGKILL"
                    self.log(f"demo session {s.sid[:8]}: didn't exit after its end; stopped with {how}")
                return
            except subprocess.TimeoutExpired:
                continue
            except OSError:
                return

    def _with_spend(self, s: _Session, obj: dict[str, Any]) -> dict[str, Any]:
        if self.spend is None or not isinstance(obj.get("data"), dict) or "spent_usd" in obj["data"]:
            return obj
        try:
            usd = self.spend(s.sid)
        except Exception:  # noqa: BLE001 - a lookup failure only loses the figure
            usd = None
        if not isinstance(usd, (int, float)) or isinstance(usd, bool) or usd < 0:
            return obj
        return {**obj, "data": {**obj["data"], "spent_usd": round(float(usd), 6)}}

    # -- the child ---------------------------------------------------------------------
    def _send(self, s: _Session, req: dict[str, Any]) -> None:
        try:
            s.proc.stdin.write(json.dumps(req) + "\n")
            s.proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass

    def _read(self, s: _Session) -> None:
        for line in s.proc.stdout:
            try:
                s.lines.put(json.loads(line))
            except ValueError:
                continue
        s.lines.put(None)  # exited
        if s.backstop:
            s.backstop.cancel()
        # CoS 5673: its output is closed, so it has exited (or is about to): reap it, whoever ended it
        # (its own end, the backstop, a signal from outside). One that keeps running is killed.
        try:
            s.proc.wait(timeout=self.end_grace_s)
        except subprocess.TimeoutExpired:
            s.proc.kill()
            s.proc.wait()
        except OSError:
            pass

    def _read_stderr(self, s: _Session, secret_values: Sequence[str]) -> None:
        n = 0
        for line in s.proc.stderr:
            n += 1
            if n <= MAX_STDERR_LINES:
                self.log(f"demo session {s.sid[:8]} stderr: {redact(line.rstrip(), secret_values)[:MAX_STDERR_CHARS]}")
        if n > MAX_STDERR_LINES:
            self.log(f"demo session {s.sid[:8]} stderr: ({n - MAX_STDERR_LINES} more lines not logged)")

    def _next(self, s: _Session, timeout: float | None) -> dict[str, Any] | None:
        try:
            obj = s.lines.get(timeout=timeout)
        except queue.Empty:
            return None
        if obj is None:
            s.ended = True
            s.lines.put(None)  # keep saying it
            return {"done": True, "exited": True}
        return obj

    def _until_done(self, s: _Session, already_done: bool = False) -> Iterator[dict[str, Any]]:
        if already_done:
            return
        while True:
            obj = self._next(s, None)
            if obj is None or "done" in obj:
                return
            yield obj

    def _stop_current(self) -> None:
        s = self.current
        if s is not None and s.proc.poll() is None and s.backstop is not None:
            s.backstop.deadline = time.monotonic()  # fire now


def _stderr_line(line: str) -> None:
    import sys

    print(line, file=sys.stderr, flush=True)


def make_server(front: DemoFront, host: str = "127.0.0.1", port: int = 0, *,
                read_timeout_s: float = READ_TIMEOUT_S):
    """A threaded HTTP server for ``front`` (the Worker's tunnel connects to it)."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            self.timeout = read_timeout_s
            super().setup()

        def _send_json(self, status: int, payload: Mapping[str, Any], *, close: bool = False) -> None:
            data = json.dumps(payload).encode()
            if close:
                self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)

        def _go(self) -> None:
            try:
                n = content_length(self.headers, MAX_BODY)
            except BadRequest as exc:
                self._send_json(exc.status, {"error": {"code": "bad_input", "message": exc.message}}, close=True)
                return
            body = self.rfile.read(n) if n else b""
            if len(body) != n:
                self._send_json(400, {"error": {"code": "bad_input", "message": "Incomplete body."}}, close=True)
                return
            r = front.handle(self.command, self.path, dict(self.headers.items()), body)
            if r.stream is None:
                self._send_json(r.status, r.json or {})
                return
            self.close_connection = True
            self.connection.settimeout(None)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            for chunk in r.stream:
                try:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                except OSError:
                    for _ in r.stream:  # the client went; let the turn finish
                        pass
                    return

        do_GET = do_POST = _go

        def log_message(self, *a: Any) -> None:  # metadata only, and not here
            pass

    srv = ThreadingHTTPServer((host, port), H)
    srv.daemon_threads = True
    srv.handle_error = lambda request, client_address: None  # no tracebacks (or request text) in logs
    return srv


# -- entrypoint (CoS 5158): python -m srd2024.gateway.demo_front --config demo.json -----------
# Builds the front from a JSON config. No service unit, port or secret placement here: those are
# the deploy's (Infra Ops). Required keys:
#   secret_file    the signing secret's file, mode 600 (never argv, never the config itself)
#   gateway_db     the gateway's Store (gateway.sqlite3): the session's spend, for the end event
#   run_state, deadline_epoch, session_cap   demo_limits.RunState
#   child_argv     the session process, e.g. ["python", "-m", "opendm.demo.child"]
#   save_dir, outbox, host, port
# Optional: module, character.
CONFIG_KEYS = ("secret_file", "gateway_db", "run_state", "deadline_epoch", "session_cap", "child_argv",
               "save_dir", "outbox", "host", "port")


def read_secret(path: Path) -> bytes:
    st = os.stat(path)
    if st.st_mode & 0o077:
        raise ValueError(f"{path} must be mode 600 (no group or other access)")
    return Path(path).read_bytes().strip()


def build(cfg: Mapping[str, Any]) -> DemoFront:
    """The front exactly as the entrypoint runs it, with the spend lookup wired."""
    from srd2024.gateway.store import Store

    missing = [k for k in CONFIG_KEYS if k not in cfg]
    if missing:
        raise ValueError(f"demo config is missing {', '.join(missing)}")
    if not (isinstance(cfg["child_argv"], list) and cfg["child_argv"] and all(isinstance(a, str) for a in cfg["child_argv"])):
        raise ValueError("child_argv must be a non-empty list of strings")
    store = Store(Path(cfg["gateway_db"]))
    run = RunState(Path(cfg["run_state"]), deadline_epoch=float(cfg["deadline_epoch"]),
                   session_cap=int(cfg["session_cap"]))
    extra = {k: str(cfg[k]) for k in ("module", "character") if k in cfg}
    return DemoFront(verifier=Verifier(read_secret(Path(cfg["secret_file"]))), run=run,
                     child_argv=cfg["child_argv"], save_dir=Path(cfg["save_dir"]), outbox=Path(cfg["outbox"]),
                     spend=store.game_spend, **extra)


def main(argv: Sequence[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m srd2024.gateway.demo_front")
    ap.add_argument("--config", required=True, type=Path)
    args = ap.parse_args(argv)
    cfg = json.loads(args.config.read_text())
    srv = make_server(build(cfg), str(cfg["host"]), int(cfg["port"]))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
