"""Gateway HTTP servers and admin CLI (#182).

Two listeners:
- public: invites (`/i/<code>`), the feedback endpoints (`/gw/...`) and everything else proxied to the tester's own
  srd-web child, routed only by the server-side session behind the cookie. It binds `--bind` (default 127.0.0.1);
  TLS is terminated in front of it by the hosting platform (Infra Ops), which is why cookies are `Secure` and
  responses carry HSTS.
- broker: 127.0.0.1 only, random port, reachable by children (`SRD_BROKER_URL`), never public.

Kill switch: the kill file exists (or `kill on` was run) -> every route answers 503 and every child is stopped.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import ipaddress
import json
import select
import socket
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .broker import Broker, Transport, urllib_transport
from .children import ChildManager
from .config import GatewayConfig, load_config
from .feedback import Feedback, pick_decision_question, read_trace
from .httputil import (
    INVITE_CODE_RE,
    SESSION_COOKIE,
    BadRequest,
    RateLimiter,
    bearer,
    content_length,
    parse_json_body,
    session_cookie,
    session_secret_from_cookie_header,
)
from .killctl import KillSwitches
from .opendm_proxy import (
    OPENDM_MAX_BODY_BYTES,
    SSE_UPSTREAM_POLL_S,
    OpenDMProxy,
    classify_opendm_route,
    is_opendm_path,
)
from .platform_header import read_platform_secret
from .store import AuditLog, Store

MAX_PROXY_RESPONSE = 32 * 1024 * 1024
MAX_TARGET = 2048
HSTS = "max-age=31536000; includeSubDomains"
# Request headers forwarded to a child (allowlist). Cookie, Authorization, Forwarded/X-Forwarded-*, Proxy-* never.
FORWARD_REQUEST_HEADERS = (
    "Accept", "Accept-Language", "Content-Type", "Origin", "Sec-Fetch-Site", "Sec-Fetch-Mode", "Sec-Fetch-Dest",
    "If-None-Match", "If-Modified-Since", "Cache-Control",
)
DROP_RESPONSE_HEADERS = frozenset({
    "server", "date", "connection", "keep-alive", "transfer-encoding", "set-cookie", "content-length",
    "proxy-authenticate", "proxy-authorization", "te", "trailer", "upgrade", "strict-transport-security",
})
# Cap one SSE readline. A line this long is dropped and the stream ends.
SSE_MAX_LINE_BYTES = 64 * 1024
GATEWAY_HEADERS = {
    "Strict-Transport-Security": HSTS,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}
_PAGE_CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"


def _client_disconnected(sock: socket.socket) -> bool:
    """True when the peer has closed (or the socket is unusable). Non-blocking peek."""
    try:
        ready, _, _ = select.select([sock], [], [], 0)
        if not ready:
            return False
        return sock.recv(1, socket.MSG_PEEK | getattr(socket, "MSG_DONTWAIT", 0)) == b""
    except (BlockingIOError, InterruptedError):
        return False
    except OSError:
        return True


def _sse_fp_buffered_len(resp: Any) -> int:
    """Count bytes already in ``resp.fp``'s buffer without blocking.

    Never call ``BufferedReader.peek`` while the underlying socket may block: on an empty
    buffer peek issues a raw read. Prefer private buffer attrs when exposed; otherwise peek
    with the socket temporarily non-blocking (#277 r2 MF1).
    """
    fp = getattr(resp, "fp", None)
    if fp is None:
        return 0
    read_buf = getattr(fp, "_read_buf", None)
    if isinstance(read_buf, (bytes, bytearray, memoryview)):
        pos = int(getattr(fp, "_read_pos", 0) or 0)
        return max(0, len(read_buf) - pos)
    for attr in ("_rbuf", "_buffer"):
        buf = getattr(fp, attr, None)
        if isinstance(buf, (bytes, bytearray, memoryview)):
            return len(buf)

    peek = getattr(fp, "peek", None)
    if not callable(peek):
        return 0
    raw = getattr(fp, "raw", None)
    sock = getattr(raw, "_sock", None) if raw is not None else None
    restore: bool | None = None
    try:
        if sock is not None:
            restore = sock.getblocking()
            sock.setblocking(False)
        try:
            buffered = peek()
        except (BlockingIOError, InterruptedError):
            return 0
        except (OSError, ValueError):
            return 0
        return len(buffered) if buffered else 0
    finally:
        if sock is not None and restore is not None:
            try:
                # setblocking(True) clears any prior socket timeout (e.g. HTTPConnection's
                # 120s → None). Harmless here: SSE upstream waits use select() polls, not
                # sock.settimeout (#269 nit after #277).
                sock.setblocking(restore)
            except OSError:
                pass


def _sse_fp_has_buffered(resp: Any) -> bool:
    """True when ``resp.fp`` already holds buffered bytes (may be chunk framing, not body)."""
    return _sse_fp_buffered_len(resp) > 0


def _sse_http_body_ready(resp: Any) -> bool:
    """True when http.client has decoded body bytes ready (safe to readline without blocking).

    For chunked responses:
    - ``chunk_left > 0``: ready if any bytes are already buffered in the current chunk.
    - ``chunk_left == 0``: finished a chunk; the next 2 buffered bytes are the chunk CRLF.
      Anything beyond that means the next chunk size/body is already in ``http.client``'s
      buffer — treat as ready so we do not ``select()``-stall on a quiet socket while a
      second event from the same TCP burst sits unread (#277 r2 MF1).
    Never use blocking ``BufferedReader.peek`` to decide readiness.
    """
    n = _sse_fp_buffered_len(resp)
    chunk_left = getattr(resp, "chunk_left", None)
    if chunk_left is None:
        return n > 0
    if chunk_left > 0:
        return n > 0
    # End of chunk: trailer CRLF is 2 bytes; more means the next chunk is buffered.
    return n > 2


def _sse_upstream_selectable(resp: Any) -> Any | None:
    """File-like with fileno() for select(). Prefer SocketIO/fp over raw._sock (often closed)."""
    fp = getattr(resp, "fp", None)
    if fp is None:
        return None
    raw = getattr(fp, "raw", None)
    for candidate in (raw, fp):
        if candidate is None:
            continue
        try:
            candidate.fileno()
        except (AttributeError, OSError, ValueError):
            continue
        else:
            return candidate
    return None


def wait_sse_upstream_readable(resp: Any, timeout: float) -> bool:
    """True if upstream has bytes ready; False when the poll interval elapses with nothing to read.

    Checks for already-decoded body bytes first, then select() on the upstream stream.
    Never sets a socket timeout — CPython SocketIO becomes unreadable after a timeout (#277 MF1).
    """
    if _sse_http_body_ready(resp):
        return True
    selectable = _sse_upstream_selectable(resp)
    if selectable is None:
        # No fileno (e.g. BytesIO in unit tests): let the caller read immediately.
        return True
    try:
        ready, _, _ = select.select([selectable], [], [], timeout)
    except (OSError, ValueError):
        return True
    return bool(ready)


class _SseClientGone(Exception):
    """Client disconnected while waiting for upstream SSE bytes."""


def read_sse_chunk(
    resp: Any,
    limit: int = SSE_MAX_LINE_BYTES,
    *,
    poll_s: float | None = None,
    client_sock: socket.socket | None = None,
) -> bytes | None:
    """Read one SSE line, or None when it is longer than `limit`.

    `b""` is EOF. A blank line (`b"\\n"`) is returned so the caller still forwards it.
    Reads are issued in small `readline` asks (at most 1 KiB). On CPython a single ask can
    still return about 1 KiB past `limit` before the line is dropped; this removes the old
    ~8 KiB chunked overshoot, not every byte past the cap.
    A line of exactly `limit` bytes with no trailing CR/LF is treated as truncated.

    When `poll_s` is set, wait with select() before each readline ask (buffer first); if the
    poll times out, peek `client_sock` and raise `_SseClientGone` when the peer has left.
    """
    buf = bytearray()
    while True:
        room = limit + 1 - len(buf)
        if room <= 0:
            return None
        ask = min(room, 1024)
        if poll_s is not None:
            while not wait_sse_upstream_readable(resp, poll_s):
                if client_sock is not None and _client_disconnected(client_sock):
                    raise _SseClientGone
                # Idle upstream longer than the poll: keep waiting; do not touch sock timeout.
        piece = resp.readline(ask)
        if piece == b"":
            if not buf:
                return b""
            if len(buf) > limit or (len(buf) == limit and not buf.endswith((b"\n", b"\r"))):
                return None
            return bytes(buf)
        buf.extend(piece)
        if len(buf) > limit:
            return None
        if buf.endswith((b"\n", b"\r")):
            return bytes(buf)
        if len(piece) < ask:
            # Short read without a newline: treat as the final partial line.
            if len(buf) == limit and not buf.endswith((b"\n", b"\r")):
                return None
            return bytes(buf)


# The invite interstitial (#213). A 303 from /i/<code> to / is a redirect inside a navigation that usually started
# cross-site (a DM link), so browsers withhold the new SameSite=Strict cookie on the redirected request, and a reload
# of that navigation stays cross-site. The 200 page sets the cookie, then a same-origin script navigates to /, which
# is a same-site request that carries it. The page is fixed bytes: the code is never reflected.
_JOINED_SCRIPT = "location.replace('/');"
_JOINED_STYLE = "body{font-family:sans-serif;max-width:36em;margin:4em auto}"


def _csp_hash(src: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(src.encode()).digest()).decode() + "'"


JOINED_CSP = (f"default-src 'none'; script-src {_csp_hash(_JOINED_SCRIPT)}; style-src {_csp_hash(_JOINED_STYLE)}; "
              "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
JOINED_PAGE = (f"<!doctype html><meta charset=utf-8><title>You're in</title><style>{_JOINED_STYLE}</style>"
               "<h1>You're in</h1><p>Your invite worked. Taking you to the playtest&hellip;</p>"
               "<p><a href=\"/\">Continue</a></p>"
               f"<script>{_JOINED_SCRIPT}</script>").encode()


def _page(title: str, text: str) -> bytes:
    import html

    return (f"<!doctype html><meta charset=utf-8><title>{html.escape(title)}</title>"
            f"<body style='font-family:sans-serif;max-width:36em;margin:4em auto'><h1>{html.escape(title)}</h1>"
            f"<p>{html.escape(text)}</p>").encode()


class Gateway:
    """Wires the pieces together. Tests build one directly with fakes for the provider transport."""

    def __init__(self, config: GatewayConfig, *, transport: Transport = urllib_transport,
                 api_key: str | None = None, platform_secret: bytes | None = None,
                 clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic,
                 bind: str = "127.0.0.1", port: int = 0) -> None:
        self.config = config
        self.clock = clock
        config.data_dir.mkdir(parents=True, exist_ok=True)
        config.data_dir.chmod(0o700)
        self.store = Store(config.data_dir / "gateway.sqlite3", clock=clock)
        self.audit = AuditLog(config.data_dir / "audit.jsonl", clock=clock)
        self.kill_switches = KillSwitches(config)
        self._killed = False
        self._kill_source: str | None = None
        self._kill_lock = threading.Lock()
        self.broker_server = _BrokerServer(self)
        self.children = ChildManager(config, self.audit, broker_url=lambda: self.broker_url, clock=clock)
        self.broker = Broker(
            config, self.store, self.audit,
            tester_for_child_key=self.children.tester_for_key, killed=self.killed,
            ai_killed=self.kill_switches.is_ai_off,
            self_url=lambda: self.broker_url, transport=transport, api_key=api_key,
            trace_reader=lambda tid, rid: read_trace(config, tid, rid),
            question_for=lambda trace, rid: pick_decision_question(trace, rid),
        )
        self.opendm_proxy: OpenDMProxy | None = None
        if config.opendm is not None:
            secret_bytes = (
                platform_secret
                if platform_secret is not None
                else read_platform_secret(config.opendm.platform_secret_file)
            )
            self.opendm_proxy = OpenDMProxy(
                upstream_url=config.opendm.upstream_url,
                platform_secret=secret_bytes,
                kill_switches=self.kill_switches,
                audit=self.audit,
                public_host=config.public_host,
                clock=clock,
                monotonic=monotonic,
            )
        self.feedback = Feedback(config, self.store, self.audit)
        self.demo = self._build_demo() if config.demo is not None else None
        lim = config.limits
        self.tester_rate = RateLimiter(lim.tester_rps, lim.tester_burst)
        self.invite_rate = RateLimiter(lim.invite_ip_per_hour / 3600.0, lim.invite_ip_per_hour)
        self.public_server = _PublicServer(self, bind, port)
        self.access_log: Callable[[str], None] = _stderr_line
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()

    def _build_demo(self) -> Any:
        """CoS 5198: the demo front, in this process, behind the public listener. Its sessions' broker
        runs are charged to one fixed tester per lane (CoS 5214 (a); the paid lane's own, opendm CoS 6172);
        their keys come from ChildManager."""
        from .demo_front import DemoFront, Verifier, read_secret
        from .demo_limits import RunState

        d = self.config.demo
        assert d is not None

        def tester(handle: str) -> str:
            row = self.store.tester_by_handle(handle)
            return str(row["id"]) if row is not None else self.store.create_tester(
                handle, start_tokens=0, token_ttl_days=1)

        tester_id = tester(d.tester_handle)
        # opendm CoS 6172/6179 (B1): the paid lane's sessions are charged to their own tester, which no
        # day cap refuses (per_run_usd still binds) and whose spend never counts toward the demo's.
        paid_id = tester(d.paid_tester_handle)
        self.broker.paid_testers = {paid_id}
        save_dir = Path(d.save_dir)
        return DemoFront(
            verifier=Verifier(read_secret(Path(d.secret_file))),
            run=RunState(Path(d.run_state), deadline_epoch=d.deadline_epoch, session_cap=d.session_cap),
            child_argv=list(d.child_argv), save_dir=save_dir, outbox=Path(d.outbox),
            module=d.module, character=d.character, spend=self.store.game_spend,
            child_env=lambda sid: self.children.demo_env(sid, tester_id, save_dir),
            lane_env={"paid": lambda sid: self.children.demo_env(sid, paid_id, save_dir)},
            on_spawn=self.children.demo_attach, log=lambda line: self.access_log(line))

    @property
    def broker_url(self) -> str:
        return f"http://127.0.0.1:{self.broker_server.server_address[1]}/broker"

    @property
    def public_url(self) -> str:
        host, port = self.public_server.server_address[:2]
        return f"http://{host}:{port}"

    # ---- kill switch

    def killed(self) -> bool:
        """Checked on every request and every second. A kill that the kill file engaged (`srd-gateway kill on`, run
        from another process) ends when the file is removed (`kill off`, #192); one engaged in-process with
        `set_kill(True)` stays latched until `set_kill(False)`."""
        file_present = self.kill_switches.is_all_off()
        if self._killed:
            if self._kill_source == "kill_file" and not file_present:
                with self._kill_lock:
                    # Re-check under the lock: a recreate between the peek and here must stay killed (#269).
                    if (
                        self._killed
                        and self._kill_source == "kill_file"
                        and not self.kill_switches.is_all_off()
                    ):
                        self._killed = False
                        self._kill_source = None
                        self.audit.write("kill_off", source="kill_file_removed")
                return self._killed
            return True
        if file_present:
            self._engage_kill("kill_file")
            return True
        return False

    def _engage_kill(self, source: str) -> None:
        with self._kill_lock:
            if self._killed:
                if source == "admin":  # an admin kill upgrades a file kill and is never downgraded (#193 MF1)
                    self._kill_source = "admin"
                return
            self._killed = True
            self._kill_source = source
        try:
            self.audit.write("kill_on", source=source)
        except OSError:
            pass
        n = self.children.stop_all(reason="kill")
        try:
            self.audit.write("kill_children", stopped=n)
        except OSError:
            pass

    def set_kill(self, on: bool) -> None:
        kf = self.config.effective_kill_file
        if on:
            # Latch as admin BEFORE touching the file, so a request or housekeeping tick in between can't engage it
            # as a file kill that `kill off` would then clear (#193 MF1).
            with self._kill_lock:
                was = self._killed
                self._killed = True
                self._kill_source = "admin"
            kf.touch()
            if not was:
                self.audit.write("kill_on", source="admin")
                n = self.children.stop_all(reason="kill")
                self.audit.write("kill_children", stopped=n)
                if self.demo is not None:  # CoS 5198
                    self.demo._stop_current()
        else:
            kf.unlink(missing_ok=True)
            with self._kill_lock:
                was = self._killed
                self._killed = False
                self._kill_source = None
            if was:
                self.audit.write("kill_off")

    # ---- lifecycle

    def start(self) -> None:
        for target in (self.public_server.serve_forever, self.broker_server.serve_forever, self._housekeeping):
            t = threading.Thread(target=target, daemon=True)
            t.start()
            self._threads.append(t)

    def _housekeeping(self) -> None:
        last_purge = 0.0
        while not self._stop.wait(1.0):
            try:
                if time.monotonic() - last_purge >= 3600:
                    last_purge = time.monotonic()
                    from .retention import purge

                    purge(self.config, self.store, self.audit)
                self.killed()
                self.children.reap_idle()
                for tid in self.children.live_testers():  # a revoke from the CLI process
                    row = self.store.one("SELECT revoked_at FROM testers WHERE id=?", (tid,))
                    if row is None or row["revoked_at"] is not None:
                        self.children.stop(tid, reason="revoke")
                for rid in self.store.expire_runs():
                    r = self.store.run(rid)
                    if r is not None:
                        with self.broker._lock:
                            self.broker._finish(rid, str(r["tester_id"]), "expired")
            except Exception as exc:  # pragma: no cover - keep the loop alive, but record it
                self.audit.write("housekeeping_error", error=type(exc).__name__)

    def shutdown(self) -> None:
        self._stop.set()
        self.public_server.shutdown()
        self.broker_server.shutdown()
        self.children.stop_all(reason="shutdown")
        if self.demo is not None:
            self.demo._stop_current()
        self.public_server.server_close()
        self.broker_server.server_close()
        self.store.close()

    def revoke(self, handle: str) -> bool:
        t = self.store.tester_by_handle(handle)
        if t is None:
            return False
        with self.broker._lock:
            for r in self.store.q("SELECT run_id FROM runs WHERE tester_id=? AND ended_at IS NULL", (str(t["id"]),)):
                self.broker._finish(str(r["run_id"]), str(t["id"]), "revoked")
        self.store.revoke_tester(str(t["id"]))
        self.children.stop(str(t["id"]), reason="revoke")
        self.audit.write("revoke", tester=str(t["id"]))
        return True


def _stderr_line(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


class _QuietErrors:
    """Client disconnects are normal; anything else goes to the audit log by type only (no traceback, no data)."""

    gw: Gateway

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            return
        self.gw.audit.write("server_error", error=type(exc).__name__)


class _PublicServer(_QuietErrors, ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, gw: Gateway, bind: str, port: int) -> None:
        self.gw = gw
        super().__init__((bind, int(port)), _PublicHandler)


class _BrokerServer(_QuietErrors, ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, gw: Gateway) -> None:
        self.gw = gw
        super().__init__(("127.0.0.1", 0), _BrokerHandler)


class _Base(BaseHTTPRequestHandler):
    server_version = "gateway"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    _unread = 0  # body bytes this request declared that haven't been read

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - never log request lines (codes, ids)
        return

    # ---- read timeouts (#185, #72 gate d)

    def setup(self) -> None:
        self.timeout = self.server.gw.config.limits.read_timeout_s  # per-read socket timeout (StreamRequestHandler)
        super().setup()

    def handle_one_request(self) -> None:
        """Each request must be fully read (request line, headers, body) within request_read_deadline_s, or the
        connection is shut down. The deadline is cancelled once the input is in, so a slow proxied response or
        model call isn't cut off."""
        self._unread = 0  # handlers are reused across keep-alive requests
        self._deadline = threading.Timer(self.server.gw.config.limits.request_read_deadline_s, self._abort_read)
        self._deadline.daemon = True
        self._deadline.start()
        try:
            super().handle_one_request()
        finally:
            self._deadline.cancel()

    def _abort_read(self) -> None:
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _input_done(self) -> None:
        self._deadline.cancel()

    def version_string(self) -> str:
        return ""

    def send_response(self, code: int, message: str | None = None) -> None:  # no Server/Date headers
        # Every reply starts here. Unread body bytes would be parsed as the next request, which is request
        # smuggling, so a reply sent before the body is read always closes the connection (#263).
        if self._unread:
            self.close_connection = True
        self._status = code
        self.log_request(code)
        self.send_response_only(code, message)

    def _reply(self, status: int, body: bytes, ctype: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for k, v in GATEWAY_HEADERS.items():
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection and not any(k.lower() == "connection" for k in (extra or {})):
            self.send_header("Connection", "close")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: Any, extra: dict[str, str] | None = None) -> None:
        self._reply(status, json.dumps(payload).encode(), "application/json; charset=utf-8", extra)

    def _html(self, status: int, title: str, text: str, extra: dict[str, str] | None = None) -> None:
        self._reply(status, _page(title, text), "text/html; charset=utf-8",
                    {"Content-Security-Policy": _PAGE_CSP, **(extra or {})})

    def _target(self) -> tuple[str, str]:
        t = self.path
        if not t.startswith("/") or t.startswith("//") or len(t) > MAX_TARGET or any(
                ord(c) < 0x21 or ord(c) > 0x7E for c in t):
            raise BadRequest(400, "Bad request target.")
        parts = urlsplit(t)
        return parts.path, t

    def _body(self, max_body: int) -> bytes:
        n = content_length(self.headers, max_body)
        data = self.rfile.read(n) if n else b""
        if len(data) != n:
            raise BadRequest(400, "Incomplete body.")
        self._unread = 0
        self._input_done()
        return data


class _PublicHandler(_Base):
    server: _PublicServer

    def do_GET(self) -> None:  # noqa: N802
        self._handle()

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle()

    def do_POST(self) -> None:  # noqa: N802
        self._handle()

    def _not_allowed(self) -> None:
        self.close_connection = True
        self._json(405, {"error": "Method not allowed."})

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_TRACE = do_CONNECT = _not_allowed  # noqa: N815

    def _client_ip(self) -> str:
        """The TCP peer, or, when `client_ip_header` is configured, that one header (the H1 probe's proven header,
        which the platform's proxy overwrites). Exactly one well-formed IP value or the shared "unknown" bucket; never
        a chain such as X-Forwarded-For (#190)."""
        name = self.server.gw.config.client_ip_header
        raw: str | None
        if name is None:
            raw = self.client_address[0]
        else:
            values = self.headers.get_all(name) or []
            if len(values) != 1:
                return "unknown"
            raw = values[0].strip()
        try:
            return str(ipaddress.ip_address(raw))
        except ValueError:
            return "unknown"

    def _handle(self) -> None:
        gw = self.server.gw
        self._status = 0  # handlers are reused across keep-alive requests
        try:
            path, target = self._target()
            if gw.killed():
                self.close_connection = True
                self._json(503, {"error": "Paused."}, {"Retry-After": "300"})
                return
            self._unread = content_length(self.headers, max_body=None)
            if path == "/healthz":
                self._json(200, {"ok": True})
                return
            if gw.demo is not None:  # CoS 5198/5214: demo mode serves the demo API and nothing else
                if path.startswith("/v1/"):
                    self._demo(path)
                else:
                    self.close_connection = True
                    self._json(404, {"error": "Not found."})
                return
            if path.startswith("/i/"):
                self._invite(path[3:])
                return
            cookies = self.headers.get_all("Cookie") or []
            secret = session_secret_from_cookie_header(cookies)
            tester_id = gw.store.session_tester(secret) if secret else None
            if gw.opendm_proxy is not None and is_opendm_path(path):
                self._opendm(tester_id, path, target)
                return
            try:
                self._authed(tester_id, path, target)
            finally:
                self._access(path, cookies, tester_id is not None)
        except BadRequest as exc:
            self.close_connection = True
            self._json(exc.status, {"error": exc.message})

    def _demo(self, path: str) -> None:
        """The signed demo API (gateway/demo_front.py): JSON, or an SSE stream passed through as it comes."""
        from .demo_front import MAX_BODY

        if self.command not in ("GET", "POST"):
            raise BadRequest(405, "Method not allowed.")
        body = self._body(MAX_BODY) if self.command == "POST" else b""
        r = self.server.gw.demo.handle(self.command, path, {k: v for k, v in self.headers.items()}, body)
        if r.stream is None:
            self._json(r.status, r.json or {})
            return
        self.close_connection = True
        self.send_response(200)
        for k, v in GATEWAY_HEADERS.items():
            self.send_header(k, v)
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

    def _authed(self, tester_id: str | None, path: str, target: str) -> None:
        gw = self.server.gw
        try:
            if tester_id is None:
                self._html(401, "Invite needed", "This playtest is invite-only. Open your invite link to start.")
                return
            if not gw.tester_rate.allow(tester_id):
                self._json(429, {"error": "Slow down."}, {"Retry-After": "2"})
                return
            if path.startswith("/gw/"):
                self._gw(tester_id, path)
                return
            self._proxy(tester_id, target)
        except BadRequest as exc:
            self.close_connection = True
            self._json(exc.status, {"error": exc.message})

    def _access(self, path: str, cookies: list[str], valid: bool) -> None:
        """One line per request to / or an authenticated route (#213): the status, whether a session cookie was sent
        and whether it was valid. Never a value, a path beyond its route class, or an IP."""
        present = any(p.strip().partition("=")[0] == SESSION_COOKIE for c in cookies for p in c.split(";"))
        route = "root" if path == "/" else "gw" if path.startswith("/gw/") else "app"
        self.server.gw.access_log(f"srd-gateway access: route={route} status={getattr(self, '_status', 0)} "
                                  f"session_cookie={'y' if present else 'n'} valid={'y' if valid else 'n'}")

    def _invite(self, code: str) -> None:
        gw = self.server.gw
        if self.command != "GET":
            raise BadRequest(405, "Method not allowed.")
        if not gw.invite_rate.allow(self._client_ip()) or not gw.store.invite_attempt_allowed(
                gw.config.limits.invite_global_per_hour):
            self._json(429, {"error": "Too many attempts."}, {"Retry-After": "3600"})
            return
        cfg = gw.config
        res = None
        if INVITE_CODE_RE.match(code):
            res = gw.store.redeem_invite(code, max_testers=cfg.limits.max_testers,
                                         session_ttl_days=cfg.session_ttl_days, start_tokens=cfg.tokens.start,
                                         token_ttl_days=cfg.tokens.expiry_days)
        if res is None:
            gw.audit.write("invite_reject")
            self._html(404, "Invite not valid", "This invite link is used, expired or wrong. Ask Patrick for a new one.")
            return
        tester_id, secret = res
        gw.audit.write("invite_redeem", tester=tester_id)
        self.send_response(200)
        for k, v in GATEWAY_HEADERS.items():  # includes Cache-Control: no-store and Referrer-Policy: no-referrer
            self.send_header(k, v)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Security-Policy", JOINED_CSP)
        self.send_header("Set-Cookie", session_cookie(secret, cfg.session_ttl_days * 86400))
        self.send_header("Content-Length", str(len(JOINED_PAGE)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(JOINED_PAGE)

    def _same_origin_post(self) -> None:
        cfg = self.server.gw.config
        if self.headers.get("Origin") != cfg.public_origin:
            raise BadRequest(403, "Origin not allowed.")
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None and site != "same-origin":
            raise BadRequest(403, "Cross-site request refused.")
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            raise BadRequest(415, "Content-Type must be application/json.")

    def _gw(self, tester_id: str, path: str) -> None:
        gw = self.server.gw
        if path == "/gw/feedback/pending" and self.command in ("GET", "HEAD"):
            self._json(200, gw.feedback.pending(tester_id))
            return
        if path == "/gw/feedback" and self.command == "POST":
            self._same_origin_post()
            payload = parse_json_body(self._body(64 * 1024))
            status, out = gw.feedback.submit(tester_id, payload)
            self._json(status, out)
            return
        raise BadRequest(404, "Not found.")

    def _proxy(self, tester_id: str, target: str) -> None:
        gw = self.server.gw
        body = self._body(gw.config.limits.max_request_body)
        child = gw.children.get_or_spawn(tester_id)
        if child is None:
            self._json(503, {"error": "The playtest is full or starting up. Try again in a minute."},
                       {"Retry-After": "60"})
            return
        gw.children.touch(tester_id)
        headers = {h: self.headers[h] for h in FORWARD_REQUEST_HEADERS if self.headers.get(h) is not None}
        headers["Host"] = gw.config.public_host
        headers["Authorization"] = f"Bearer {child.token}"
        if body:
            headers["Content-Length"] = str(len(body))
        try:
            conn = http.client.HTTPConnection("127.0.0.1", child.port, timeout=120)
            conn.request(self.command, target, body=body or None, headers=headers)
            resp = conn.getresponse()
            data = resp.read(MAX_PROXY_RESPONSE + 1)
            status, resp_headers = resp.status, resp.getheaders()
            conn.close()
        except (OSError, http.client.HTTPException):
            self._json(502, {"error": "Your game session isn't responding. Reload in a moment."})
            return
        if len(data) > MAX_PROXY_RESPONSE:
            self._json(502, {"error": "Response too large."})
            return
        extra = {k: v for k, v in resp_headers if k.lower() not in DROP_RESPONSE_HEADERS
                 and k not in GATEWAY_HEADERS and k.lower() != "content-type"}
        ctype = next((v for k, v in resp_headers if k.lower() == "content-type"), "application/octet-stream")
        self.send_response(status)
        for k, v in GATEWAY_HEADERS.items():
            if k == "Cache-Control" and any(h.lower() == "cache-control" for h in extra):
                continue
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _filter_opendm_response_headers(
        self, resp_headers: list[tuple[str, str]],
    ) -> tuple[str, list[tuple[str, str]], bool]:
        ctype = "application/octet-stream"
        extra: list[tuple[str, str]] = []
        has_cache_control = False
        gw_lower = {k.lower() for k in GATEWAY_HEADERS}
        for k, v in resp_headers:
            kl = k.lower()
            if kl == "content-type":
                ctype = v
                continue
            if kl == "set-cookie":
                cookie_name = v.partition("=")[0].strip()
                if cookie_name == SESSION_COOKIE:
                    continue
                extra.append((k, v))
                continue
            if kl in DROP_RESPONSE_HEADERS:
                continue
            if kl == "cache-control":
                has_cache_control = True
                extra.append((k, v))
                continue
            if kl in gw_lower:
                continue
            extra.append((k, v))
        return ctype, extra, has_cache_control

    def _opendm(self, tester_id: str | None, path: str, target: str) -> None:
        gw = self.server.gw
        assert gw.opendm_proxy is not None
        try:
            body = self._body(OPENDM_MAX_BODY_BYTES)
        except BadRequest as exc:
            if exc.status == 413:
                self.close_connection = True
                route = classify_opendm_route(self.command, path, self.headers.get("Accept") or "")
                gw.audit.write("opendm_request", route=route, method=self.command, status=413)
                self._json(
                    413,
                    {"ok": False, "error": {"code": "payload_too_large", "message": "Request body too large."}},
                )
                return
            raise

        # Only assert a host identity the gateway itself verified via its session cookie;
        # all seat/invite/view tokens are authenticated by OpenDM itself under principal "platform".
        principal = f"host:{tester_id}" if tester_id is not None else "platform"

        def _write_response(status: int, resp_headers: list[tuple[str, str]], data: bytes) -> None:
            ctype, extra, has_cc = self._filter_opendm_response_headers(resp_headers)
            self.send_response(status)
            for k, v in GATEWAY_HEADERS.items():
                if k == "Cache-Control" and has_cc:
                    continue
                self.send_header(k, v)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _stream_sse(status: int, resp_headers: list[tuple[str, str]], resp: Any) -> None:
            self.close_connection = True
            ctype, extra, has_cc = self._filter_opendm_response_headers(resp_headers)
            self.send_response(status)
            for k, v in GATEWAY_HEADERS.items():
                if k == "Cache-Control" and has_cc:
                    continue
                self.send_header(k, v)
            self.send_header("Content-Type", ctype)
            self.send_header("Connection", "close")
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            if self.command == "HEAD":
                return
            try:
                while True:
                    try:
                        chunk = read_sse_chunk(
                            resp,
                            poll_s=SSE_UPSTREAM_POLL_S,
                            client_sock=self.connection,
                        )
                    except _SseClientGone:
                        return
                    if chunk is None or chunk == b"":
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionError, OSError):
                return

        gw.opendm_proxy.forward_request(
            method=self.command,
            path=path,
            target=target,
            incoming_headers=self.headers,
            body=body,
            client_ip=self._client_ip(),
            principal=principal,
            write_response=_write_response,
            stream_sse=_stream_sse,
        )


class _BrokerHandler(_Base):
    server: _BrokerServer

    def do_POST(self) -> None:  # noqa: N802
        gw = self.server.gw
        try:
            host = self.headers.get("Host", "")
            if host != f"127.0.0.1:{self.server.server_address[1]}":
                raise BadRequest(403, "Host not allowed.")
            path, _ = self._target()
            raw = self._body(1024 * 1024)
            body = parse_json_body(raw) if raw else {}
            auth = bearer(self.headers.get("Authorization"))
            if path == "/broker/runs":
                status, out = gw.broker.issue_run(auth, body)
            elif path == "/broker/v1/chat/completions" and isinstance(body, dict) and body.get("stream") is True:
                res = gw.broker.chat_stream(auth, body)
                if isinstance(res, tuple):
                    status, out = res
                else:
                    self._sse(res)
                    return
            elif path == "/broker/v1/chat/completions":
                status, out = gw.broker.chat(auth, body)
            elif path == "/broker/v1/gemini/generate":  # CoS 4983: the Master's tool turns (dm_tools.py)
                res = (gw.broker.generate_stream(auth, body) if isinstance(body, dict) and body.get("stream") is True
                       else gw.broker.generate(auth, body))
                if isinstance(res, tuple):
                    status, out = res
                else:
                    self._sse(res)
                    return
            elif path.startswith("/broker/runs/") and path.endswith("/end"):
                status, out = gw.broker.end_run(auth, path[len("/broker/runs/"):-len("/end")], body)
            elif path.startswith("/broker/runs/") and path.endswith("/calls"):  # opendm CoS 5614
                status, out = gw.broker.run_calls(auth, path[len("/broker/runs/"):-len("/calls")], body)
            else:
                raise BadRequest(404, "Not found.")
            self._json(status, out)
        except BadRequest as exc:
            self.close_connection = True
            self._json(exc.status, {"error": exc.message})

    def _sse(self, chunks: Any) -> None:
        """A broker stream to the child: each chunk as it comes; the connection closes after it."""
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            for chunk in chunks:
                self.wfile.write(chunk)
                self.wfile.flush()
        except OSError:  # the child went away; the broker settles the call when the stream is closed
            pass
        finally:
            close = getattr(chunks, "close", None)
            if close is not None:
                close()

    def _not_allowed(self) -> None:
        self.close_connection = True
        self._json(405, {"error": "Method not allowed."})

    do_GET = do_HEAD = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _not_allowed  # noqa: N815


# ---------------------------------------------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="srd-gateway", description="Invite-only hosted playtest gateway (#182).")
    p.add_argument("--config", required=True, help="Gateway config JSON (no secrets in it).")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="Run the gateway.")
    s.add_argument("--bind", default="127.0.0.1", help="Public listener address (default 127.0.0.1).")
    s.add_argument("--port", type=int, default=8080)
    i = sub.add_parser("invite", help="Create a single-use invite link for a tester handle.")
    i.add_argument("handle")
    r = sub.add_parser("revoke", help="Revoke a tester: delete their sessions and stop their child.")
    r.add_argument("handle")
    k = sub.add_parser("kill", help="Kill switch: 'on' makes every route 503 and stops all children.")
    k.add_argument("state", choices=["on", "off"])
    sub.add_parser("status", help="Testers, tokens and today's spend.")
    pg = sub.add_parser("purge", help="Apply the retention policy now (traces/feedback after the playtest window, "
                                      "old audit lines).")
    pg.add_argument("--dry-run", action="store_true", help="Report what would be purged; change nothing.")
    c = sub.add_parser("calibrate", help="Run real LLM-seat matches through the broker; report tokens and USD per run. "
                                         "Spends real budget (counts toward the global daily cap).")
    c.add_argument("--runs", type=int, default=3, help="Number of runs, 1-10 (default 3).")
    c.add_argument("--scenario", default="goblin-ambush", help="Built-in scenario the LLM party plays.")
    c.add_argument("--seed", type=int, default=1)
    c.add_argument("--max-tokens", type=int, default=None, help="Per-call output cap (<= provider.max_tokens).")
    c.add_argument("--provider-api", choices=["openai", "gemini"], default=None,
                   help="Override provider.api for this calibration (e.g. the native Gemini path, #190).")
    c.add_argument("--stream", action="store_true", help="With --provider-api gemini: use streamGenerateContent.")
    return p


_HANDLE_OK = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-.")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config(args.config)
    if args.cmd == "serve":
        gw = Gateway(config, bind=args.bind, port=args.port)
        gw.start()
        print(f"srd-gateway: public listener on {gw.public_url}; broker on 127.0.0.1 (internal)", flush=True)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            gw.shutdown()
        return 0
    if args.cmd == "calibrate":
        from .calibrate import calibrate

        if args.max_tokens is not None and not 16 <= args.max_tokens <= config.provider.max_tokens:
            print(f"--max-tokens must be 16..{config.provider.max_tokens}", file=sys.stderr)
            return 2
        if args.provider_api is not None or args.stream:
            import dataclasses

            api = args.provider_api or config.provider.api
            if args.stream and api != "gemini":
                print("--stream needs the gemini API", file=sys.stderr)
                return 2
            config = dataclasses.replace(config, provider=dataclasses.replace(
                config.provider, api=api, gemini_stream=bool(args.stream)))
        gw = Gateway(config, bind="127.0.0.1", port=0)
        gw.start()
        try:
            report = calibrate(gw, runs=args.runs, scenario=args.scenario, seed=args.seed, max_tokens=args.max_tokens)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        finally:
            gw.shutdown()
        print(json.dumps(report, indent=2))
        return 0 if report["summary"]["completed_runs"] == args.runs else 1
    config.data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(config.data_dir / "gateway.sqlite3")
    audit = AuditLog(config.data_dir / "audit.jsonl", clock=time.time)
    if args.cmd == "invite":
        if not (1 <= len(args.handle) <= 40 and set(args.handle) <= _HANDLE_OK):
            print("handle: 1-40 of letters, digits, _ - .", file=sys.stderr)
            return 2
        code = store.create_invite(args.handle, config.invite_ttl_days)
        audit.write("invite_create", handle=args.handle)
        print(f"{config.public_origin}/i/{code}")
        return 0
    if args.cmd == "revoke":
        t = store.tester_by_handle(args.handle)
        if t is None or not store.revoke_tester(str(t["id"])):
            print("no such active tester", file=sys.stderr)
            return 1
        audit.write("revoke", tester=str(t["id"]))
        print("revoked; the running gateway stops their child within a few seconds")
        return 0
    if args.cmd == "kill":
        kf = config.effective_kill_file
        if args.state == "on":
            kf.touch()
        else:
            kf.unlink(missing_ok=True)
        audit.write("kill_toggle", state=args.state)
        print(f"kill switch {args.state} ({kf}); a running gateway "
              + ("returns 503 and stops every child within about a second" if args.state == "on"
                 else "resumes within about a second (children respawn on the next visit)"))
        return 0
    if args.cmd == "purge":
        from .retention import purge

        print(json.dumps(purge(config, store, audit, dry_run=args.dry_run), indent=2))
        return 0
    if args.cmd == "status":
        rows = store.q("SELECT id, handle, revoked_at FROM testers ORDER BY created_at")
        print(json.dumps({
            "testers": [{"handle": r["handle"], "revoked": r["revoked_at"] is not None,
                         "tokens": store.token_balance(str(r["id"])),
                         "spent_today_usd": round(store.spent_today(str(r["id"])), 4)} for r in rows],
            "spent_today_usd": round(store.spent_today(), 4),
            "kill": KillSwitches(config).is_all_off(),
        }, indent=2))
        return 0
    return 2  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())
