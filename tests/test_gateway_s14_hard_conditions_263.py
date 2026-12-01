"""Tests and per-condition mutation checks for S14 exposure hard conditions (#263).

Covers the three CTO hard conditions from the PR #262 review:
1. Two different Content-Length values return 400 and close the connection (`httputil.py`).
2. Kill-file check fails safe: missing file (ENOENT) means on, any other OSError means off (`killctl.py`).
3. SSE concurrency cap counts upstream `text/event-stream` responses, not the request class (`opendm_proxy.py`).

Also includes one isolated, non-destructive mutant per condition proving the tests catch regressions.
"""

from __future__ import annotations

import errno
import hashlib
import http.client
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import urlsplit

from srd2024.gateway.config import GatewayConfig, OpenDMConfig, Pricing, ProviderConfig
from srd2024.gateway.httputil import BadRequest, content_length
from srd2024.gateway.killctl import KillSwitches
from srd2024.gateway.opendm_proxy import (
    OPENDM_MAX_SSE_PER_SEAT,
    OpenDMProxy,
    classify_opendm_route,
)
from srd2024.gateway.platform_header import PLATFORM_HEADER_NAME, ReplayCache, verify_platform_header
from srd2024.gateway.server import Gateway
from srd2024.gateway.store import AuditLog

REPO_ROOT = Path(__file__).resolve().parent.parent


class _FakeClock:
    def __init__(self, initial: float = 1_750_000_000.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now


def _make_config(data_dir: Path, *, opendm: OpenDMConfig | None = None, kill_file: Path | None = None) -> GatewayConfig:
    return GatewayConfig(
        public_origin="https://playtest.example.test",
        data_dir=data_dir,
        provider=ProviderConfig(
            base_url="http://127.0.0.1:9999/v1",
            model="test-model",
            pricing=Pricing(input_per_mtok=1.0, output_per_mtok=2.0),
            auth="none",
        ),
        srd_web_cmd=("python3", "bin/srd-web"),
        kill_file=kill_file,
        dm_enabled=True,
        opendm=opendm,
    )


def _read_http_response_until_eof(sock: socket.socket) -> bytes:
    chunks: list[bytes] = []
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _read_single_http_response(sock: socket.socket) -> bytes:
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            return buf
        buf += chunk
    head, rest = buf.split(b"\r\n\r\n", 1)
    cl = 0
    for line in head.split(b"\r\n")[1:]:
        k, _, v = line.partition(b":")
        if k.strip().lower() == b"content-length":
            cl = int(v.strip())
    while len(rest) < cl:
        chunk = sock.recv(4096)
        if not chunk:
            break
        rest += chunk
    return head + b"\r\n\r\n" + rest[:cl]


# ---------------------------------------------------------------------------------------------------------------
# Condition 1: Two different Content-Length values return 400 and close the connection
# ---------------------------------------------------------------------------------------------------------------


class TestCondition1ConflictingContentLength(unittest.TestCase):
    def test_content_length_rejects_conflicting_duplicate_and_comma_values(self) -> None:
        # Two different Content-Length headers in an HTTPMessage-like object
        msg_diff = Message()
        msg_diff["Content-Length"] = "5"
        msg_diff["Content-Length"] = "10"
        with self.assertRaises(BadRequest) as cm:
            content_length(msg_diff, 1024)
        self.assertEqual(cm.exception.status, 400)

        # Leading-zero ambiguity ("5" vs "05") is also rejected
        msg_zero = Message()
        msg_zero["Content-Length"] = "5"
        msg_zero["Content-Length"] = "05"
        with self.assertRaises(BadRequest) as cm_zero:
            content_length(msg_zero, 1024)
        self.assertEqual(cm_zero.exception.status, 400)

        # Comma-separated differing values in one header
        for raw in ("5, 10", "0, 1", "5, ", "5, abc", "٥", "-1", "+5", "5\r"):
            with self.subTest(raw=raw):
                msg = Message()
                msg["Content-Length"] = raw
                with self.assertRaises(BadRequest) as cm_bad:
                    content_length(msg, 1024)
                self.assertEqual(cm_bad.exception.status, 400)

        # One valid + one invalid duplicate header
        msg_mixed = Message()
        msg_mixed["Content-Length"] = "5"
        msg_mixed["Content-Length"] = "notanumber"
        with self.assertRaises(BadRequest) as cm_mixed:
            content_length(msg_mixed, 1024)
        self.assertEqual(cm_mixed.exception.status, 400)

        # Identical valid values collapse cleanly (RFC 9112 §6.3)
        msg_same = Message()
        msg_same["Content-Length"] = "5"
        msg_same["Content-Length"] = "5"
        self.assertEqual(content_length(msg_same, 1024), 5)

        msg_same_csv = Message()
        msg_same_csv["Content-Length"] = "5, 5"
        self.assertEqual(content_length(msg_same_csv, 1024), 5)

        # max_body=None validates syntax/conflict without enforcing 413 yet
        self.assertEqual(content_length({"Content-Length": "999999"}, None), 999999)
        with self.assertRaises(BadRequest) as cm_none_diff:
            content_length({"Content-Length": ["5", "10"]}, None)
        self.assertEqual(cm_none_diff.exception.status, 400)

        # max_body still enforces 413
        with self.assertRaises(BadRequest) as cm_413:
            content_length({"Content-Length": "11"}, 10)
        self.assertEqual(cm_413.exception.status, 413)

        # Duplicate Transfer-Encoding headers are rejected with 411
        msg_te = Message()
        msg_te["Transfer-Encoding"] = ""
        msg_te["Transfer-Encoding"] = "chunked"
        with self.assertRaises(BadRequest) as cm_te:
            content_length(msg_te, 1024)
        self.assertEqual(cm_te.exception.status, 411)

        # TE + Content-Length together is 400 (smuggling shape), not 411.
        msg_both = Message()
        msg_both["Transfer-Encoding"] = "chunked"
        msg_both["Content-Length"] = "5"
        with self.assertRaises(BadRequest) as cm_both:
            content_length(msg_both, 1024)
        self.assertEqual(cm_both.exception.status, 400)
        self.assertIn("conflict", str(cm_both.exception).lower())

        # Non-chunked Transfer-Encoding is still refused (411), not silently ignored.
        with self.assertRaises(BadRequest) as cm_gzip:
            content_length({"Transfer-Encoding": "gzip"}, 1024)
        self.assertEqual(cm_gzip.exception.status, 411)

        # Header name case must not matter for the TE probe.
        with self.assertRaises(BadRequest) as cm_case:
            content_length({"transfer-encoding": "chunked"}, 1024)
        self.assertEqual(cm_case.exception.status, 411)

        # Obs-fold style continuation whitespace in a TE value is still TE (411).
        with self.assertRaises(BadRequest) as cm_fold:
            content_length({"Transfer-Encoding": "chunked\r\n\t"}, 1024)
        self.assertEqual(cm_fold.exception.status, 411)

    def test_live_gateway_conflicting_content_length_returns_400_and_closes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw = Gateway(_make_config(Path(tmp) / "gw"), clock=_FakeClock())
            gw.access_log = lambda _line: None
            gw.start()
            self.addCleanup(gw.shutdown)

            pub_host, pub_port = gw.public_server.server_address[:2]
            broker_port = gw.broker_server.server_address[1]

            # Baseline: normal HTTP/1.1 keep-alive connection stays open for a second request
            with socket.create_connection((pub_host, pub_port), timeout=5) as s:
                s.sendall(b"GET /healthz HTTP/1.1\r\nHost: playtest.example.test\r\n\r\n")
                r1 = _read_single_http_response(s)
                self.assertTrue(r1.startswith(b"HTTP/1.1 200 "), r1)
                s.sendall(b"GET /healthz HTTP/1.1\r\nHost: playtest.example.test\r\nConnection: close\r\n\r\n")
                r2 = _read_http_response_until_eof(s)
                self.assertTrue(r2.startswith(b"HTTP/1.1 200 "), r2)

            # Public listener: two different Content-Length headers + pipelined second request.
            # Do NOT half-close write side; server itself must close the connection after 400.
            cases = [
                (
                    "duplicate_headers_on_healthz",
                    pub_port,
                    b"POST /healthz HTTP/1.1\r\n"
                    b"Host: playtest.example.test\r\n"
                    b"Content-Length: 5\r\n"
                    b"Content-Length: 10\r\n"
                    b"\r\n"
                    b"12345"
                    b"GET /healthz HTTP/1.1\r\nHost: playtest.example.test\r\n\r\n",
                ),
                (
                    "comma_separated_on_root",
                    pub_port,
                    b"POST / HTTP/1.1\r\n"
                    b"Host: playtest.example.test\r\n"
                    b"Content-Length: 4, 8\r\n"
                    b"\r\n"
                    b"1234"
                    b"GET /healthz HTTP/1.1\r\nHost: playtest.example.test\r\n\r\n",
                ),
                (
                    "duplicate_headers_on_broker",
                    broker_port,
                    f"POST /broker/runs HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{broker_port}\r\n"
                    f"Content-Length: 2\r\n"
                    f"Content-Length: 9\r\n"
                    f"\r\n"
                    f"{{}}"
                    f"POST /broker/runs HTTP/1.1\r\nHost: 127.0.0.1:{broker_port}\r\n\r\n".encode("ascii"),
                ),
            ]
            for label, port, payload in cases:
                with self.subTest(case=label):
                    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
                        s.sendall(payload)
                        raw = _read_http_response_until_eof(s)
                    self.assertTrue(raw.startswith(b"HTTP/1.1 400 "), raw)
                    header_block = raw.split(b"\r\n\r\n", 1)[0].lower()
                    self.assertIn(b"connection: close", header_block)
                    # Only a single HTTP response was sent before the server closed the socket
                    self.assertEqual(raw.count(b"HTTP/1.1 "), 1, raw)


class TestUnreadBodyClosesConnection(unittest.TestCase):
    """MF1 (#267 review): a body the gateway doesn't read must never be parsed as the next request."""

    SMUGGLED = b"GET /no-such-route HTTP/1.1\r\nHost: playtest.example.test\r\n\r\n"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.gw = Gateway(_make_config(Path(tmp.name) / "gw"), clock=_FakeClock())
        self.gw.access_log = lambda _line: None
        self.gw.start()
        self.addCleanup(self.gw.shutdown)
        code = self.gw.store.create_invite("alice", 7)
        redeemed = self.gw.store.redeem_invite(
            code, max_testers=5, session_ttl_days=30, start_tokens=1, token_ttl_days=30
        )
        assert redeemed is not None
        self.cookie = f"Cookie: __Host-srdpt={redeemed[1]}\r\n"

    def _send(self, method: str, path: str, *, cookie: str = "", then: bytes = b"") -> tuple[bytes, bool]:
        """Send one request whose body is itself a request, then `then`. Returns everything the
        server sent, and whether the server closed the connection. Our side stays open."""
        head = (
            f"{method} {path} HTTP/1.1\r\nHost: playtest.example.test\r\n{cookie}"
            f"Content-Length: {len(self.SMUGGLED)}\r\n\r\n"
        )
        got = b""
        with socket.create_connection(self.gw.public_server.server_address[:2], timeout=5) as s:
            s.sendall(head.encode("ascii") + self.SMUGGLED + then)
            s.settimeout(2)
            try:
                while chunk := s.recv(4096):
                    got += chunk
            except TimeoutError:
                return got, False
        return got, True

    def _assert_one_response_then_close(self, status: int, method: str, path: str, *, cookie: str = "") -> None:
        raw, closed = self._send(method, path, cookie=cookie)
        self.assertTrue(raw.startswith(f"HTTP/1.1 {status} ".encode("ascii")), raw)
        self.assertEqual(raw.count(b"HTTP/1.1 "), 1, raw)
        self.assertIn(b"connection: close", raw.split(b"\r\n\r\n", 1)[0].lower())
        self.assertTrue(closed, "the server must close the connection")

    def test_healthz(self) -> None:
        for method in ("POST", "GET", "HEAD"):
            with self.subTest(method=method):
                self._assert_one_response_then_close(200, method, "/healthz")

    def test_invite(self) -> None:
        with self.subTest(case="invalid code"):
            self._assert_one_response_then_close(404, "GET", "/i/not-a-code")
        with self.subTest(case="redeemed"):  # writes its own headers, without _reply
            self._assert_one_response_then_close(200, "GET", f"/i/{self.gw.store.create_invite('bob', 7)}")
        with self.subTest(case="rate limited"), mock.patch.object(self.gw.invite_rate, "allow", return_value=False):
            self._assert_one_response_then_close(429, "GET", "/i/not-a-code")

    def test_unauthenticated_401(self) -> None:
        for method in ("POST", "GET"):
            with self.subTest(method=method):
                self._assert_one_response_then_close(401, method, "/")

    def test_tester_rate_limit_429(self) -> None:
        with mock.patch.object(self.gw.tester_rate, "allow", return_value=False):
            self._assert_one_response_then_close(429, "POST", "/", cookie=self.cookie)

    def test_feedback_pending(self) -> None:
        self._assert_one_response_then_close(200, "GET", "/gw/feedback/pending", cookie=self.cookie)

    def test_a_body_that_was_read_keeps_the_connection_open(self) -> None:
        after = b"GET /healthz HTTP/1.1\r\nHost: playtest.example.test\r\nConnection: close\r\n\r\n"
        with mock.patch.object(self.gw.children, "get_or_spawn", return_value=None):
            raw, closed = self._send("POST", "/", cookie=self.cookie, then=after)
        # The proxy reads the whole body, so the next response is for `after`, not for the body.
        self.assertTrue(raw.startswith(b"HTTP/1.1 503 "), raw)
        self.assertEqual(raw.count(b"HTTP/1.1 "), 2, raw)
        self.assertIn(b"HTTP/1.1 200 ", raw)
        self.assertTrue(closed)


# ---------------------------------------------------------------------------------------------------------------
# Condition 2: Kill-file check fails safe (missing file -> on; any other OSError -> off)
# ---------------------------------------------------------------------------------------------------------------


class TestCondition2KillFileFailSafe(unittest.TestCase):
    def test_missing_file_is_on_and_present_file_is_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "uncreated_dir"
            switches = KillSwitches(_make_config(data_dir))
            # Missing parent dir -> ENOENT -> ON (False)
            self.assertFalse(switches.is_all_off())
            self.assertFalse(switches.is_ai_off())
            self.assertFalse(switches.is_say2_off())
            self.assertEqual(switches.active_flags(), ())

            # Existing empty dir, missing files -> ENOENT -> ON (False)
            data_dir.mkdir()
            self.assertFalse(switches.is_all_off())
            self.assertFalse(switches.is_ai_off())
            self.assertFalse(switches.is_say2_off())

            # Present files -> OFF (True)
            switches.set_switch("all", "off")
            switches.set_switch("ai", "off")
            switches.set_switch("say2", "off")
            self.assertTrue(switches.is_all_off())
            self.assertTrue(switches.is_ai_off())
            self.assertTrue(switches.is_say2_off())
            self.assertEqual(switches.active_flags(), ("ai", "say2"))

    def test_dangling_symlink_at_kill_ai_is_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            switches = KillSwitches(_make_config(Path(tmp)))
            switches.ai_file.symlink_to(Path(tmp) / "missing-target")
            self.assertFalse(switches.ai_file.exists())  # exists() follows the link, so it would say "on"
            self.assertTrue(switches.is_ai_off())
            self.assertEqual(switches.active_flags(), ("ai",))
            self.assertFalse(switches.is_all_off())

    def test_oserrors_fail_safe_as_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Real FS NotADirectoryError (ENOTDIR): Path.exists() fails open (False), fail-safe must be OFF (True)
            not_a_dir = root / "regular_file"
            not_a_dir.write_text("not a directory", encoding="utf-8")
            sw_enotdir = KillSwitches(_make_config(not_a_dir))
            self.assertTrue(sw_enotdir.is_all_off())
            self.assertTrue(sw_enotdir.is_ai_off())
            self.assertTrue(sw_enotdir.is_say2_off())
            self.assertEqual(sw_enotdir.active_flags(), ("ai", "say2"))

            # 2. Real FS ELOOP (symlink loop): Path.exists() fails open (False), fail-safe must be OFF (True)
            loop_a = root / "loop_a"
            loop_b = root / "loop_b"
            os.symlink(loop_b, loop_a)
            os.symlink(loop_a, loop_b)
            sw_eloop = KillSwitches(_make_config(loop_a))
            self.assertTrue(sw_eloop.is_all_off())
            self.assertTrue(sw_eloop.is_ai_off())
            self.assertTrue(sw_eloop.is_say2_off())
            self.assertEqual(sw_eloop.active_flags(), ("ai", "say2"))

            # 3. Real FS PermissionError (chmod 0o000) when running non-root
            perm_dir = root / "perm_dir"
            perm_dir.mkdir(mode=0o700)
            if hasattr(os, "geteuid") and os.geteuid() != 0:
                os.chmod(perm_dir, 0o000)
                try:
                    sw_perm = KillSwitches(_make_config(perm_dir))
                    self.assertTrue(sw_perm.is_all_off())
                    self.assertTrue(sw_perm.is_ai_off())
                    self.assertTrue(sw_perm.is_say2_off())
                    self.assertEqual(sw_perm.active_flags(), ("ai", "say2"))
                finally:
                    os.chmod(perm_dir, 0o700)

            # 4. Deterministic mocked OSErrors (EACCES, EIO, ESTALE, ELOOP) across all three switches
            sw = KillSwitches(_make_config(root / "normal_dir"))
            for exc in (
                PermissionError(errno.EACCES, "Permission denied"),
                OSError(errno.EIO, "Input/output error"),
                OSError(errno.ESTALE, "Stale file handle"),
                OSError(errno.ELOOP, "Too many symbolic links"),
            ):
                with self.subTest(exc=repr(exc)):
                    with mock.patch.object(Path, "lstat", side_effect=exc):
                        self.assertTrue(sw.is_all_off())
                        self.assertTrue(sw.is_ai_off())
                        self.assertTrue(sw.is_say2_off())
                        self.assertEqual(sw.active_flags(), ("ai", "say2"))

    def test_gateway_killed_fails_safe_to_503_on_kill_file_oserror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "gw"
            gw = Gateway(_make_config(data_dir), clock=_FakeClock())
            gw.access_log = lambda _line: None
            gw.start()
            self.addCleanup(gw.shutdown)

            pub_host, pub_port = gw.public_server.server_address[:2]
            kill_path = gw.config.effective_kill_file
            real_lstat = Path.lstat

            def _fail_kill_file(path_obj: Path) -> Any:
                if path_obj == kill_path:
                    raise OSError(errno.EIO, "simulated disk error")
                return real_lstat(path_obj)

            with mock.patch.object(Path, "lstat", autospec=True, side_effect=_fail_kill_file):
                conn = http.client.HTTPConnection(pub_host, pub_port, timeout=5)
                try:
                    conn.request("GET", "/healthz")
                    resp = conn.getresponse()
                    resp.read()
                    self.assertEqual(resp.status, 503)
                finally:
                    conn.close()


# ---------------------------------------------------------------------------------------------------------------
# Condition 3: SSE cap counts upstream event-stream responses, not the request class
# ---------------------------------------------------------------------------------------------------------------


class _FlexibleOpenDMUpstream(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, *, secret: bytes, clock: Any) -> None:
        self.secret = secret
        self.clock = clock
        self.replay_cache = ReplayCache()
        self._lock = threading.Lock()
        self.sse_streams: list[tuple[threading.Event, threading.Event]] = []
        super().__init__(("127.0.0.1", 0), _FlexibleOpenDMHandler)

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"

    def register_sse(self) -> tuple[threading.Event, threading.Event]:
        entered = threading.Event()
        release = threading.Event()
        with self._lock:
            self.sse_streams.append((entered, release))
        return entered, release

    def release_all_sse(self) -> None:
        with self._lock:
            for _, rel in self.sse_streams:
                rel.set()


class _FlexibleOpenDMHandler(BaseHTTPRequestHandler):
    server: _FlexibleOpenDMUpstream
    protocol_version = "HTTP/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _handle(self) -> None:
        raw_hdr = self.headers.get(PLATFORM_HEADER_NAME)
        if not raw_hdr:
            self._send_json(401, {"ok": False, "error": "missing_platform_header"})
            return
        verify_platform_header(
            raw_hdr,
            secret=self.server.secret,
            method=self.command,
            target=self.path,
            clock=self.server.clock,
            replay_cache=self.server.replay_cache,
        )
        length = int(self.headers.get("Content-Length") or "0")
        if length > 0:
            self.rfile.read(length)

        parsed = urlsplit(self.path)
        path = parsed.path

        # Non-SSE request classes that return real text/event-stream responses:
        # - GET /v1/games/<g>/seats/<s>/feed (classify_opendm_route -> "api")
        # - GET /v/<token> (classify_opendm_route -> "view")
        # - POST /v1/games/<g>/seats/<s>/say (classify_opendm_route -> "say")
        # Plus standard /events when query is NOT ?json=1.
        if (
            path.endswith("/feed")
            or path.startswith("/v/")
            or (path.endswith("/events") and "json=1" not in parsed.query)
        ):
            self._send_sse("TEXT/EVENT-STREAM; charset=utf-8" if "upper=1" in parsed.query else "text/event-stream; charset=utf-8")
            return

        # SSE request class (/events?json=1 or /state with Accept: text/event-stream) returning JSON (NOT SSE)
        if path.endswith("/events") and "json=1" in parsed.query:
            self._send_json(401, {"ok": False, "error": "unauthorized_non_sse"})
            return

        # Media-type prefix lookalike (must NOT be treated as text/event-stream)
        if path.endswith("/lookalike"):
            raw = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream-custom")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        self._send_json(200, {"ok": True, "path": path})

    def _send_sse(self, ctype: str) -> None:
        entered, release = self.server.register_sse()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(b"event: ready\ndata: {}\n\n")
        self.wfile.flush()
        entered.set()
        release.wait(timeout=10.0)
        try:
            self.wfile.write(b"event: done\ndata: {}\n\n")
            self.wfile.flush()
        except OSError:
            pass

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = _handle
    do_POST = _handle


class TestCondition3SSECapCountsUpstreamResponses(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "data"
        self.wall_clock = _FakeClock(1_750_000_000.0)
        self.mono_clock = _FakeClock(1000.0)
        self.secret = ("test_plat_" + secrets.token_urlsafe(24)).encode("ascii")
        self.config = _make_config(self.data_dir)
        self.audit = AuditLog(self.data_dir / "audit.jsonl", clock=self.wall_clock)
        self.kill_switches = KillSwitches(self.config)
        self.upstream = _FlexibleOpenDMUpstream(secret=self.secret, clock=self.wall_clock)
        self.upstream_thread = threading.Thread(
            target=self.upstream.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.upstream_thread.start()
        self.proxy = OpenDMProxy(
            upstream_url=self.upstream.url,
            platform_secret=self.secret,
            kill_switches=self.kill_switches,
            audit=self.audit,
            public_host="playtest.example.test",
            clock=self.wall_clock,
            monotonic=self.mono_clock,
        )

    def tearDown(self) -> None:
        self.upstream.release_all_sse()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.upstream_thread.join(timeout=5.0)
        self._tmp.cleanup()

    def _open_stream(
        self,
        *,
        path: str,
        target: str | None = None,
        accept: str = "application/json",
        principal: str = "seat:g1:s1",
    ) -> tuple[threading.Thread, threading.Event, dict[str, Any]]:
        ready = threading.Event()
        out: dict[str, Any] = {}

        def _stream_sse(status: int, headers: list[tuple[str, str]], resp: Any) -> None:
            out["sse_status"] = status
            while True:
                line = resp.readline()
                if not line:
                    break
                if line.startswith(b"data:") and not ready.is_set():
                    ready.set()

        def _write(status: int, headers: list[tuple[str, str]], data: bytes) -> None:
            out["write_status"] = status
            out["write_headers"] = {k.lower(): v for k, v in headers}
            out["write_data"] = data
            ready.set()

        def _run() -> None:
            out["return_status"] = self.proxy.forward_request(
                method="GET",
                path=path,
                target=target or path,
                incoming_headers={"Accept": accept},
                body=b"",
                client_ip="198.51.100.10",
                principal=principal,
                write_response=_write,
                stream_sse=_stream_sse,
            )

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        return t, ready, out

    def _sync_call(
        self,
        *,
        path: str,
        target: str | None = None,
        accept: str = "application/json",
        principal: str = "seat:g1:s1",
    ) -> tuple[int, dict[str, str], bytes]:
        captured: dict[str, Any] = {}

        def _write(status: int, headers: list[tuple[str, str]], data: bytes) -> None:
            captured["status"] = status
            captured["headers"] = {k.lower(): v for k, v in headers}
            captured["data"] = data

        ret = self.proxy.forward_request(
            method="GET",
            path=path,
            target=target or path,
            incoming_headers={"Accept": accept},
            body=b"",
            client_ip="198.51.100.11",
            principal=principal,
            write_response=_write,
        )
        self.assertEqual(captured["status"], ret)
        return ret, captured["headers"], captured["data"]

    def test_non_sse_request_class_upstream_event_stream_is_capped(self) -> None:
        # Confirm request class is NOT "sse"
        feed_path = "/v1/games/g1/seats/s1/feed"
        self.assertEqual(classify_opendm_route("GET", feed_path, "application/json"), "api")

        threads: list[threading.Thread] = []
        outputs: list[dict[str, Any]] = []
        for i in range(OPENDM_MAX_SSE_PER_SEAT):
            target = f"{feed_path}?upper=1" if i == 0 else feed_path
            t, ready, out = self._open_stream(path=feed_path, target=target, accept="application/json")
            self.assertTrue(ready.wait(timeout=5.0), f"stream {i + 1} did not start")
            self.assertEqual(out.get("sse_status"), 200)
            threads.append(t)
            outputs.append(out)

        self.assertEqual(self.proxy._sse_active.get("seat:g1:s1"), OPENDM_MAX_SSE_PER_SEAT)

        # 6th concurrent upstream event-stream on the non-SSE request class MUST be rejected with 429
        t6, ready6, out6 = self._open_stream(path=feed_path, accept="application/json")
        self.assertTrue(ready6.wait(timeout=5.0))
        t6.join(timeout=5.0)
        self.assertFalse(t6.is_alive())
        self.assertEqual(out6["return_status"], 429)
        self.assertEqual(out6["write_headers"].get("retry-after"), "5")
        self.assertEqual(json.loads(out6["write_data"])["error"]["code"], "rate_limited")
        self.assertEqual(self.proxy._sse_active.get("seat:g1:s1"), OPENDM_MAX_SSE_PER_SEAT)

        # Meanwhile, an "sse"-classified request whose upstream returns JSON (NOT event-stream) MUST succeed!
        self.assertEqual(classify_opendm_route("GET", "/v1/games/g1/seats/s1/events", "text/event-stream"), "sse")
        st_json_events, _, raw_json_events = self._sync_call(
            path="/v1/games/g1/seats/s1/events",
            target="/v1/games/g1/seats/s1/events?json=1",
            accept="text/event-stream",
        )
        self.assertEqual(st_json_events, 401)
        self.assertEqual(json.loads(raw_json_events)["error"], "unauthorized_non_sse")

        self.assertEqual(classify_opendm_route("GET", "/v1/games/g1/seats/s1/state", "text/event-stream"), "sse")
        st_state, _, raw_state = self._sync_call(
            path="/v1/games/g1/seats/s1/state",
            accept="text/event-stream",
        )
        self.assertEqual(st_state, 200)
        self.assertTrue(json.loads(raw_state)["ok"])

        # Media-type prefix lookalike (text/event-stream-custom) is NOT treated as SSE
        st_look, _, _ = self._sync_call(
            path="/v1/games/g1/seats/s1/lookalike",
            accept="application/json",
        )
        self.assertEqual(st_look, 200)
        self.assertEqual(self.proxy._sse_active.get("seat:g1:s1"), OPENDM_MAX_SSE_PER_SEAT)

        # Release all streams -> active map empties cleanly
        self.upstream.release_all_sse()
        for t, out in zip(threads, outputs):
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
            self.assertEqual(out["return_status"], 200)
        self.assertEqual(self.proxy._sse_active, {})

    def test_closing_one_of_five_streams_frees_exactly_one_slot(self) -> None:
        feed_path = "/v1/games/g1/seats/s1/feed"
        streams = []
        for i in range(OPENDM_MAX_SSE_PER_SEAT):
            t, ready, out = self._open_stream(path=feed_path)
            self.assertTrue(ready.wait(timeout=5.0), f"stream {i + 1} did not start")
            streams.append((t, out))

        # Streams start one at a time, so the upstream's list is in the same order.
        self.upstream.sse_streams[0][1].set()
        streams[0][0].join(timeout=5.0)
        self.assertFalse(streams[0][0].is_alive())
        self.assertEqual(self.proxy._sse_active.get("seat:g1:s1"), OPENDM_MAX_SSE_PER_SEAT - 1)

        t_new, ready_new, out_new = self._open_stream(path=feed_path)
        self.assertTrue(ready_new.wait(timeout=5.0))
        self.assertEqual(out_new.get("sse_status"), 200)
        self.assertTrue(all(t.is_alive() for t, _ in streams[1:]), "the other 4 streams stay up")
        self.assertEqual(self.proxy._sse_active.get("seat:g1:s1"), OPENDM_MAX_SSE_PER_SEAT)

        # Only one slot was freed, so the next stream is refused.
        t_over, ready_over, out_over = self._open_stream(path=feed_path)
        self.assertTrue(ready_over.wait(timeout=5.0))
        t_over.join(timeout=5.0)
        self.assertEqual(out_over["return_status"], 429)
        self.assertTrue(all(t.is_alive() for t in (*(t for t, _ in streams[1:]), t_new)))

        self.upstream.release_all_sse()
        for t in (*(t for t, _ in streams[1:]), t_new):
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
        self.assertEqual(self.proxy._sse_active, {})

    def test_view_route_upstream_event_stream_is_also_capped(self) -> None:
        # /v/<tok> classifies as "view", NOT "sse" — upstream event-stream responses must still be capped at 5
        view_path = "/v/viewtok123"
        self.assertEqual(classify_opendm_route("GET", view_path, "text/event-stream"), "view")

        threads: list[threading.Thread] = []
        for i in range(OPENDM_MAX_SSE_PER_SEAT):
            t, ready, out = self._open_stream(path=view_path, accept="text/event-stream", principal="platform")
            self.assertTrue(ready.wait(timeout=5.0), f"view stream {i + 1} did not start")
            self.assertEqual(out.get("sse_status"), 200)
            threads.append(t)

        t6, ready6, out6 = self._open_stream(path=view_path, accept="text/event-stream", principal="platform")
        self.assertTrue(ready6.wait(timeout=5.0))
        t6.join(timeout=5.0)
        self.assertEqual(out6["return_status"], 429)

        self.upstream.release_all_sse()
        for t in threads:
            t.join(timeout=5.0)
        self.assertEqual(self.proxy._sse_active, {})


# ---------------------------------------------------------------------------------------------------------------
# Per-condition mutation checks (isolated, non-destructive temp copy of src/)
# ---------------------------------------------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestS14HardConditionMutants263(unittest.TestCase):
    """Apply one targeted mutant per condition in an isolated temp copy and verify our test kills it."""

    def _assert_mutant_killed(
        self,
        *,
        rel_source: str,
        old_snippet: str,
        new_snippet: str,
        target_test: str,
    ) -> None:
        real_file = REPO_ROOT / rel_source
        before_hash = _sha256(real_file)
        with tempfile.TemporaryDirectory(prefix="srd2024-s14-mutant-") as tmp:
            mutated_src = Path(tmp) / "src"
            shutil.copytree(
                REPO_ROOT / "src",
                mutated_src,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            target_file = mutated_src / Path(rel_source).relative_to("src")
            original_text = target_file.read_text(encoding="utf-8")
            self.assertEqual(
                original_text.count(old_snippet),
                1,
                f"Expected exact single match of mutant target in {rel_source}",
            )
            target_file.write_text(original_text.replace(old_snippet, new_snippet, 1), encoding="utf-8")

            env = dict(os.environ)
            env["PYTHONPATH"] = str(mutated_src)
            proc = subprocess.run(
                [sys.executable, "-m", "unittest", target_test],
                cwd=str(REPO_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
                check=False,
            )

        self.assertEqual(_sha256(real_file), before_hash, "Real source file must never be modified")
        self.assertNotEqual(
            proc.returncode,
            0,
            f"Mutant in {rel_source} ({old_snippet!r} -> {new_snippet!r}) SURVIVED {target_test}!\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )

    def test_mutant_1_conflicting_content_length_is_caught(self) -> None:
        self._assert_mutant_killed(
            rel_source="src/srd2024/gateway/httputil.py",
            old_snippet='raw_values = _header_values(headers, "Content-Length")',
            new_snippet='raw_values = _header_values(headers, "Content-Length")[:1]',
            target_test=(
                "tests.test_gateway_s14_hard_conditions_263."
                "TestCondition1ConflictingContentLength."
                "test_live_gateway_conflicting_content_length_returns_400_and_closes"
            ),
        )

    def test_mutant_2_kill_file_oserror_fail_open_is_caught(self) -> None:
        self._assert_mutant_killed(
            rel_source="src/srd2024/gateway/killctl.py",
            old_snippet="    except OSError:\n        return True",
            new_snippet="    except OSError:\n        return False",
            target_test=(
                "tests.test_gateway_s14_hard_conditions_263."
                "TestCondition2KillFileFailSafe."
                "test_oserrors_fail_safe_as_off"
            ),
        )

    def test_mutant_3_sse_cap_request_class_bypass_is_caught(self) -> None:
        self._assert_mutant_killed(
            rel_source="src/srd2024/gateway/opendm_proxy.py",
            old_snippet="                if not self.acquire_sse(seat_key):",
            new_snippet='                if route == "sse" and not self.acquire_sse(seat_key):',
            target_test=(
                "tests.test_gateway_s14_hard_conditions_263."
                "TestCondition3SSECapCountsUpstreamResponses."
                "test_non_sse_request_class_upstream_event_stream_is_capped"
            ),
        )

    def test_mutant_4_unread_body_keeps_connection_open_is_caught(self) -> None:
        self._assert_mutant_killed(
            rel_source="src/srd2024/gateway/server.py",
            old_snippet="        if self._unread:\n",
            new_snippet="        if False:\n",
            target_test="tests.test_gateway_s14_hard_conditions_263.TestUnreadBodyClosesConnection.test_healthz",
        )


if __name__ == "__main__":
    unittest.main()
