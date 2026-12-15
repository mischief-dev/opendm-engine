"""Tests for OpenDM loopback proxy, header signing, killctl flags, and §9 rate limits (C2 / S12)."""

from __future__ import annotations

import http.client
import json
import os
import secrets
import socket
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import urlsplit

from srd2024.gateway.config import ConfigError, GatewayConfig, OpenDMConfig, Pricing, ProviderConfig, config_from_dict, load_config
from srd2024.gateway.httputil import SESSION_COOKIE, RateLimiter
from srd2024.gateway.killctl import KillSwitches, main as killctl_main
from srd2024.gateway.opendm_proxy import (
    OPENDM_ACTION_RPM,
    OPENDM_CHAT_RPM,
    OPENDM_IP_RPM,
    OPENDM_JOIN_IP_RPM,
    OPENDM_MAX_BODY_BYTES,
    OPENDM_MAX_SSE_PER_SEAT,
    OPENDM_SAY_RPM,
    OPENDM_SEAT_RPM,
    SSE_UPSTREAM_POLL_S,
    OpenDMProxy,
    classify_opendm_route,
    extract_seat_key,
    is_opendm_path,
    parse_loopback_upstream,
)
from srd2024.gateway.platform_header import (
    PLATFORM_HEADER_NAME,
    PlatformHeaderError,
    ReplayCache,
    verify_platform_header,
)
from srd2024.gateway.server import (
    DROP_RESPONSE_HEADERS,
    SSE_MAX_LINE_BYTES,
    Gateway,
    _PublicHandler,
    _sse_http_body_ready,
    read_sse_chunk,
    wait_sse_upstream_readable,
)
from srd2024.gateway.store import AuditLog

REPO_ROOT = Path(__file__).resolve().parent.parent


class _FakeClock:
    def __init__(self, initial: float = 1_700_000_000.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _FakeOpenDMServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, *, secret: bytes, clock: Callable[[], float]) -> None:
        self.secret = secret
        self.clock = clock
        self.replay_cache = ReplayCache()
        self._lock = threading.Lock()
        self.request_count = 0
        self.sse_streams: list[tuple[threading.Event, threading.Event]] = []
        # "default" | "idle_then_extra" | "split_line" | "two_chunks_one_write" — see _handle_sse.
        self.sse_mode = "default"
        self.sse_idle_s = 0.35
        self.require_seat_cookie: str | None = None
        self.delay_s = 0.0  # #335 review: a slow upstream, for the concurrency test
        self.not_found_paths: set[str] = set()
        self.extra_sse_paths: set[str] = set()
        super().__init__(("127.0.0.1", 0), _FakeOpenDMHandler)

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"

    def register_sse_stream(self) -> tuple[threading.Event, threading.Event]:
        entered = threading.Event()
        release = threading.Event()
        with self._lock:
            self.sse_streams.append((entered, release))
        return entered, release

    def release_all_sse(self) -> None:
        with self._lock:
            for _, release in self.sse_streams:
                release.set()


class _FakeOpenDMHandler(BaseHTTPRequestHandler):
    server: _FakeOpenDMServer
    # HTTP/1.1 + chunked SSE so the client body stream's select() stays idle until bytes arrive
    # (HTTP/1.0 close-delimited bodies make SocketIO spuriously readable under select).
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _handle(self) -> None:
        with self.server._lock:
            self.server.request_count += 1
        if self.server.delay_s:
            time.sleep(self.server.delay_s)

        raw_hdr = self.headers.get(PLATFORM_HEADER_NAME)
        if not raw_hdr:
            self._send_json(401, {"ok": False, "error": "missing_platform_header"})
            return
        try:
            verified = verify_platform_header(
                raw_hdr,
                secret=self.server.secret,
                method=self.command,
                target=self.path,
                clock=self.server.clock,
                replay_cache=self.server.replay_cache,
            )
        except PlatformHeaderError as exc:
            self._send_json(401, {"ok": False, "error": str(exc)})
            return

        path_only = urlsplit(self.path).path
        if self.command == "GET" and (path_only.endswith("/events") or path_only in self.server.extra_sse_paths):
            self._handle_sse(verified.principal, sorted(verified.kill_flags))
            return

        length = int(self.headers.get("Content-Length") or "0")
        body = self.rfile.read(length) if length > 0 else b""
        if path_only in self.server.not_found_paths:
            self._send_json(404, {"ok": False, "error": "not_found"})
            return
        if self.server.require_seat_cookie is not None and extract_seat_key(path_only) is not None:
            cookie_hdr = self.headers.get("Cookie") or ""
            cookie_parts = [p.strip() for p in cookie_hdr.split(";") if p.strip()]
            if self.server.require_seat_cookie not in cookie_parts:
                self._send_json(401, {"ok": False, "error": "unauthorized"})
                return
        received_headers = {k.lower(): v for k, v in self.headers.items()}
        extra_headers: list[tuple[str, str]] = []
        if path_only == "/v1/join":
            extra_headers.append(("Set-Cookie", "__Host-opendm=seat_cookie_ok; HttpOnly; Secure; SameSite=Strict"))
            extra_headers.append(("Set-Cookie", f"{SESSION_COOKIE}=attacker_overwrite; HttpOnly; Secure"))
        self._send_json(
            200,
            {
                "ok": True,
                "method": self.command,
                "target": self.path,
                "principal": verified.principal,
                "kill_flags": sorted(verified.kill_flags),
                "headers": received_headers,
                "body_len": len(body),
            },
            extra_headers=extra_headers,
        )

    def _write_chunk(self, data: bytes) -> None:
        self.wfile.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
        self.wfile.flush()

    def _end_chunked(self) -> None:
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _handle_sse(self, principal: str, kill_flags: list[str]) -> None:
        entered, release = self.server.register_sse_stream()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        payload = json.dumps({"principal": principal, "kill_flags": kill_flags})
        mode = self.server.sse_mode
        idle_s = float(self.server.sse_idle_s)
        try:
            if mode == "idle_then_extra":
                self._write_chunk(f"event: ready\ndata: {payload}\n\n".encode("utf-8"))
                entered.set()
                time.sleep(idle_s)
                self._write_chunk(b"event: after_idle\ndata: still-here\n\n")
                release.wait(timeout=10.0)
                self._write_chunk(b"event: done\ndata: {}\n\n")
                self._end_chunked()
                return
            if mode == "split_line":
                self._write_chunk(f"event: ready\ndata: {payload}\n\n".encode("utf-8"))
                entered.set()
                # Partial line, then idle past the gateway poll, then finish the line.
                self._write_chunk(b"event: sp")
                time.sleep(idle_s)
                self._write_chunk(b"lit\ndata: across-wake\n\n")
                release.set()
                self._end_chunked()
                return
            if mode == "two_chunks_one_write":
                # Two full SSE events in one TCP write (two chunk frames). After the gateway
                # finishes event 1, chunk_left==0 while event 2 still sits in http.client's
                # buffer — readiness must not wait on select() (#277 r2 MF1).
                e1 = f"event: ready\ndata: {payload}\n\n".encode("utf-8")
                e2 = b"event: second\ndata: already-buffered\n\n"
                blob = (
                    f"{len(e1):x}\r\n".encode("ascii")
                    + e1
                    + b"\r\n"
                    + f"{len(e2):x}\r\n".encode("ascii")
                    + e2
                    + b"\r\n"
                )
                self.wfile.write(blob)
                self.wfile.flush()
                entered.set()
                time.sleep(idle_s)
                release.set()
                self._end_chunked()
                return
            self._write_chunk(f"event: ready\ndata: {payload}\n\n".encode("utf-8"))
            entered.set()
            release.wait(timeout=10.0)
            self._write_chunk(b"event: done\ndata: {}\n\n")
            self._end_chunked()
        except OSError:
            pass

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        for k, v in (extra_headers or []):
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    do_GET = _handle
    do_POST = _handle
    do_HEAD = _handle


def _make_config(data_dir: Path) -> GatewayConfig:
    return GatewayConfig(
        public_origin="https://playtest.example",
        data_dir=data_dir,
        provider=ProviderConfig(
            base_url="https://api.example/v1",
            model="test-model",
            pricing=Pricing(input_per_mtok=1.0, output_per_mtok=2.0),
            auth="none",
        ),
        srd_web_cmd=("python3", "-m", "srd2024.web"),
    )


# #335: a seat route is charged to its seat only when the request carries a credential.
SEAT_COOKIE = {"Cookie": "__Host-opendm=seat-token"}


def _capture_call(
    proxy: OpenDMProxy,
    *,
    method: str,
    path: str,
    target: str | None = None,
    incoming_headers: Any = None,
    body: bytes = b"",
    client_ip: str = "198.51.100.10",
    principal: str = "seat:g1:s1",
) -> tuple[int, dict[str, str], dict[str, Any]]:
    captured: dict[str, Any] = {}

    def _write(status: int, headers: list[tuple[str, str]], data: bytes) -> None:
        captured["status"] = status
        captured["headers"] = {k.lower(): v for k, v in headers}
        captured["data"] = data

    ret = proxy.forward_request(
        method=method,
        path=path,
        target=target or path,
        incoming_headers=incoming_headers or {},
        body=body,
        client_ip=client_ip,
        principal=principal,
        write_response=_write,
    )
    assert captured["status"] == ret
    return ret, captured["headers"], json.loads(captured["data"].decode("utf-8"))


class TestOpenDMProxyS12(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "data"
        self.wall_clock = _FakeClock(1_700_000_000.0)
        self.mono_clock = _FakeClock(1000.0)
        self.secret = b"FAKE_PLATFORM_SECRET_DO_NOT_LEAK_999"
        self.config = _make_config(self.data_dir)
        self.audit = AuditLog(self.data_dir / "audit.jsonl", clock=self.wall_clock)
        self.kill_switches = KillSwitches(self.config)
        self.upstream = _FakeOpenDMServer(secret=self.secret, clock=self.wall_clock)
        self.upstream_thread = threading.Thread(
            target=self.upstream.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self.upstream_thread.start()
        self.proxy = OpenDMProxy(
            upstream_url=self.upstream.url,
            platform_secret=self.secret,
            kill_switches=self.kill_switches,
            audit=self.audit,
            public_host="playtest.example",
            clock=self.wall_clock,
            monotonic=self.mono_clock,
        )
        self._extra_gateways: list[Gateway] = []

    def tearDown(self) -> None:
        for gw in self._extra_gateways:
            try:
                gw.shutdown()
            except Exception:
                pass
        self._extra_gateways.clear()
        self.upstream.release_all_sse()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.upstream_thread.join(timeout=5.0)
        self._tmp.cleanup()

    # ---- 1. Loopback-only upstream & route helpers ----

    def test_loopback_upstream_enforcement(self) -> None:
        self.assertEqual(parse_loopback_upstream("http://127.0.0.1:1"), ("127.0.0.1", 1))
        self.assertEqual(parse_loopback_upstream("http://127.0.0.1:8080"), ("127.0.0.1", 8080))
        self.assertEqual(parse_loopback_upstream("http://127.0.0.1:65535"), ("127.0.0.1", 65535))

        bad_urls = [
            "https://evil.example",
            "http://10.0.0.1:8080",
            "http://127.0.0.1:8080/path",
            "http://127.0.0.1:8080/",
            "http://127.0.0.1:8080?x=1",
            "http://127.0.0.1:8080#frag",
            "http://user:pass@127.0.0.1:8080",
            "https://127.0.0.1:8080",
            "http://localhost:8080",
            "http://[::1]:8080",
            "http://127.0.0.1",
            "http://127.0.0.1:0",
            "http://127.0.0.1:65536",
            "http://127.0.0.1:08080",
            "http://127.0.0.1:8080\n",
            "",
        ]
        for bad in bad_urls:
            with self.subTest(url=bad):
                with self.assertRaises(ValueError):
                    parse_loopback_upstream(bad)
                with self.assertRaises(ValueError):
                    OpenDMProxy(
                        upstream_url=bad,
                        platform_secret=self.secret,
                        kill_switches=self.kill_switches,
                        audit=self.audit,
                        public_host="playtest.example",
                    )

        with self.assertRaises(ValueError):
            OpenDMProxy(
                upstream_url=self.upstream.url,
                platform_secret=b"too-short",
                kill_switches=self.kill_switches,
                audit=self.audit,
                public_host="playtest.example",
            )

    def test_path_and_route_classification(self) -> None:
        self.assertTrue(is_opendm_path("/v1/join"))
        self.assertTrue(is_opendm_path("/v1/join/"))
        self.assertTrue(is_opendm_path("/v1/join%2F"))
        self.assertTrue(is_opendm_path("//v1/join"))
        self.assertTrue(is_opendm_path("/v1/games/g1/../../v1/join"))
        self.assertTrue(is_opendm_path("/play/g1"))
        self.assertTrue(is_opendm_path("/j/inv1"))
        self.assertTrue(is_opendm_path("/v/v1"))
        self.assertFalse(is_opendm_path("/v1/games/g1/../../../../healthz"))
        self.assertFalse(is_opendm_path("/gw/feedback"))
        self.assertFalse(is_opendm_path("/healthz"))
        self.assertFalse(is_opendm_path("/"))

        self.assertEqual(extract_seat_key("/v1/games/g1/seats/s1/say"), "seat:g1:s1")
        self.assertEqual(extract_seat_key("/v1/games/g1/seats/s%31/say"), "seat:g1:s1")
        self.assertEqual(extract_seat_key("/v1/games/g1/seats/s1//say"), "seat:g1:s1")
        self.assertEqual(extract_seat_key("/v1/games/g1/seats/s1/./say"), "seat:g1:s1")
        self.assertEqual(extract_seat_key("/v1/games/g1/seats/s1/chat/"), "seat:g1:s1")
        self.assertEqual(extract_seat_key("/v1/games/g1/seats/s1/actions/"), "seat:g1:s1")
        self.assertEqual(extract_seat_key("/v1/games/g_1-a/seats/s_2-b"), "seat:g_1-a:s_2-b")
        self.assertIsNone(extract_seat_key("/v1/join"))
        self.assertIsNone(extract_seat_key("/v1/games/g1/seats/bad!id/say"))
        self.assertIsNone(extract_seat_key("/v1/games/g1/seats/%ZZ/say"))

        self.assertEqual(classify_opendm_route("GET", "/j/inv1"), "join")
        self.assertEqual(classify_opendm_route("POST", "/v1/join"), "join")
        self.assertEqual(classify_opendm_route("POST", "/v1/join/"), "join")
        self.assertEqual(classify_opendm_route("POST", "/v1/join%2F"), "join")
        self.assertEqual(classify_opendm_route("GET", "/v/token123"), "view")
        self.assertEqual(classify_opendm_route("GET", "/play/g1"), "board")
        self.assertEqual(classify_opendm_route("POST", "/v1/games/g1/seats/s1/say"), "say")
        self.assertEqual(classify_opendm_route("POST", "/v1/games/g1/seats/s1/Say"), "say")
        self.assertEqual(classify_opendm_route("POST", "/v1/games/g1/seats/s1/SAY"), "say")
        self.assertEqual(classify_opendm_route("POST", "/v1/games/g1/seats/s1/say/"), "say")
        self.assertEqual(classify_opendm_route("POST", "/v1/games/g1/seats/s1/SAY/"), "say")
        self.assertEqual(classify_opendm_route("POST", "/v1/games/g1/seats/s1/say//"), "say")
        self.assertEqual(classify_opendm_route("POST", "/v1/games/g1/seats/s1//say"), "say")
        self.assertEqual(classify_opendm_route("POST", "/v1/games/g1/seats/s1/./say"), "say")
        self.assertEqual(classify_opendm_route("POST", "/v1/games/g1/seats/s%31/say"), "say")
        self.assertEqual(classify_opendm_route("POST", "/v1/games/g1/seats/s1/say%2F"), "say")
        self.assertEqual(classify_opendm_route("POST", "/v1/games/g1/seats/s1/say%2f"), "say")
        self.assertEqual(classify_opendm_route("GET", "/v1/games/g1/seats/s1/SAY"), "api")
        self.assertEqual(classify_opendm_route("GET", "/v1/games/g1/seats/s1/say/"), "api")
        self.assertEqual(classify_opendm_route("POST", "/v1/games/g1/seats/s1/Chat"), "api")
        self.assertEqual(classify_opendm_route("POST", "/v1/games/g1/seats/s1/chat"), "chat")
        self.assertEqual(classify_opendm_route("POST", "/v1/games/g1/seats/s1/chat/"), "chat")
        self.assertEqual(classify_opendm_route("POST", "/v1/games/g1/seats/s1/actions"), "action")
        self.assertEqual(classify_opendm_route("POST", "/v1/games/g1/seats/s1/actions/"), "action")
        self.assertEqual(classify_opendm_route("GET", "/v1/games/g1/seats/s1/events"), "sse")
        self.assertEqual(classify_opendm_route("GET", "/v1/games/g1/seats/s1/events/"), "sse")
        self.assertEqual(classify_opendm_route("GET", "/v1/games/g1/state", "text/event-stream"), "sse")
        self.assertEqual(classify_opendm_route("GET", "/v1/games/g1/state"), "api")

    # ---- 2. Header stripping & HMAC signing ----

    def test_forbidden_headers_stripped_and_platform_header_signed(self) -> None:
        spoofed_headers = {
            "X-Platform-Principal": "v1;p=dm:attacker;ts=1;n=aaaaaaaaaaaaaaaa;k=;sig=" + ("0" * 64),
            "X-Forwarded-For": "1.2.3.4",
            "X-Forwarded-Proto": "http",
            "X-Forwarded-Host": "evil.example",
            "Forwarded": "for=1.2.3.4;proto=http",
            "Proxy-Authorization": "Basic Zm9vOmJhcg==",
            "X-OpenDM-Kill-AI": "0",
            "X-OpenDM-Admin": "true",
            "Host": "evil.example",
            "accept": "application/json",
            "content-type": "application/json",
            "Cookie": "opendm_seat=tok123",
            "X-SRD-CSRF": "csrf-val",
            "Last-Event-ID": "42",
        }
        status, _, body = _capture_call(
            self.proxy,
            method="POST",
            path="/v1/games/g1/seats/s1/actions",
            target="/v1/games/g1/seats/s1/actions?seq=7",
            incoming_headers=spoofed_headers,
            body=b'{"kind":"move"}',
            principal="seat:g1:s1",
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["principal"], "seat:g1:s1")
        self.assertEqual(body["kill_flags"], [])
        self.assertEqual(body["target"], "/v1/games/g1/seats/s1/actions?seq=7")

        rx = body["headers"]
        # Forbidden headers must never reach upstream
        for forbidden in (
            "x-forwarded-for",
            "x-forwarded-proto",
            "x-forwarded-host",
            "forwarded",
            "proxy-authorization",
            "x-opendm-kill-ai",
            "x-opendm-admin",
        ):
            self.assertNotIn(forbidden, rx)

        # Spoofed principal was replaced by freshly signed gateway header
        self.assertNotIn("dm:attacker", rx["x-platform-principal"])
        self.assertIn("p=seat:g1:s1", rx["x-platform-principal"])

        # Host overridden with public_host; allowlisted headers preserved
        self.assertEqual(rx["host"], "playtest.example")
        self.assertEqual(rx["accept"], "application/json")
        self.assertEqual(rx["content-type"], "application/json")
        self.assertEqual(rx["cookie"], "opendm_seat=tok123")
        self.assertEqual(rx["x-srd-csrf"], "csrf-val")
        self.assertEqual(rx["last-event-id"], "42")

        # Repeat identical request: fresh nonce must still pass ReplayCache on upstream
        status2, _, body2 = _capture_call(
            self.proxy,
            method="POST",
            path="/v1/games/g1/seats/s1/actions",
            target="/v1/games/g1/seats/s1/actions?seq=7",
            incoming_headers=spoofed_headers,
            body=b'{"kind":"move"}',
            principal="seat:g1:s1",
        )
        self.assertEqual(status2, 200)
        self.assertNotEqual(body2["headers"]["x-platform-principal"], rx["x-platform-principal"])

        # Also verify email.message.Message / HTTPMessage incoming_headers handling (multiple Cookie headers)
        msg = Message()
        msg["Cookie"] = "a=1"
        msg["Cookie"] = "b=2"
        msg["x-platform-principal"] = "spoofed"
        msg["X-Forwarded-For"] = "9.9.9.9"
        msg["X-OpenDM-Kill-AI"] = "0"
        built = self.proxy.build_upstream_headers(
            method="GET",
            target="/v1/games/g1/state",
            incoming_headers=msg,
            principal="seat:g1:s1",
            body_len=0,
        )
        self.assertEqual(built["Cookie"], "a=1; b=2")
        self.assertNotIn("X-Forwarded-For", built)
        self.assertNotIn("X-OpenDM-Kill-AI", built)
        self.assertNotIn("Content-Length", built)
        verified_built = verify_platform_header(
            built[PLATFORM_HEADER_NAME],
            secret=self.secret,
            method="GET",
            target="/v1/games/g1/state",
            clock=self.wall_clock,
            replay_cache=ReplayCache(),
        )
        self.assertEqual(verified_built.principal, "seat:g1:s1")

    # ---- 3. killctl flag propagation ----

    def test_killctl_flags_embedded_and_cleared_in_signed_header(self) -> None:
        status, _, body = _capture_call(self.proxy, method="GET", path="/v1/games/g1/state")
        self.assertEqual(status, 200)
        self.assertEqual(body["kill_flags"], [])

        self.kill_switches.set_switch("ai", "off", audit=self.audit)
        status, _, body = _capture_call(self.proxy, method="GET", path="/v1/games/g1/state")
        self.assertEqual(status, 200)
        self.assertEqual(body["kill_flags"], ["ai"])

        self.kill_switches.set_switch("say2", "off", audit=self.audit)
        status, _, body = _capture_call(self.proxy, method="GET", path="/v1/games/g1/state")
        self.assertEqual(status, 200)
        self.assertEqual(body["kill_flags"], ["ai", "say2"])

        self.kill_switches.set_switch("ai", "on", audit=self.audit)
        status, _, body = _capture_call(self.proxy, method="GET", path="/v1/games/g1/state")
        self.assertEqual(status, 200)
        self.assertEqual(body["kill_flags"], ["say2"])

        self.kill_switches.set_switch("say2", "on", audit=self.audit)
        status, _, body = _capture_call(self.proxy, method="GET", path="/v1/games/g1/state")
        self.assertEqual(status, 200)
        self.assertEqual(body["kill_flags"], [])

    # ---- 4. Spec §9 Rate Limits (deterministic monotonic clock) ----

    def test_rate_limit_per_ip_120_rpm(self) -> None:
        for i in range(OPENDM_IP_RPM):
            status, _, _ = _capture_call(
                self.proxy,
                method="GET",
                path="/v1/games/g1/state",
                target=f"/v1/games/g1/state?i={i}",
                client_ip="203.0.113.1",
                principal=f"seat:g1:s{i}",
            )
            self.assertEqual(status, 200, f"request {i + 1} should succeed")

        status, hdrs, body = _capture_call(
            self.proxy,
            method="GET",
            path="/v1/games/g1/state",
            client_ip="203.0.113.1",
            principal="seat:g1:s999",
        )
        self.assertEqual(status, 429)
        self.assertEqual(hdrs.get("retry-after"), "5")
        self.assertEqual(body["error"]["code"], "rate_limited")

        # Advancing monotonic clock by 1s refills 2 tokens -> next request succeeds
        self.mono_clock.advance(1.0)
        status_after, _, _ = _capture_call(
            self.proxy,
            method="GET",
            path="/v1/games/g1/state",
            client_ip="203.0.113.1",
            principal="seat:g1:s999",
        )
        self.assertEqual(status_after, 200)

    def test_rate_limit_join_ip_10_rpm_on_j_and_v1_join(self) -> None:
        # 10 requests to /j/inv1 allowed, 11th -> 429
        for i in range(OPENDM_JOIN_IP_RPM):
            status, _, _ = _capture_call(
                self.proxy,
                method="GET",
                path="/j/inv1",
                client_ip="203.0.113.2",
                principal="platform",
            )
            self.assertEqual(status, 200, f"/j/inv1 request {i + 1} should succeed")

        status, hdrs, body = _capture_call(
            self.proxy,
            method="GET",
            path="/j/inv1",
            client_ip="203.0.113.2",
            principal="platform",
        )
        self.assertEqual(status, 429)
        self.assertEqual(hdrs.get("retry-after"), "60")
        self.assertEqual(body["error"]["retry_after_s"], 60)

        # Separate IP: 10 requests to POST /v1/join allowed, 11th -> 429
        for i in range(OPENDM_JOIN_IP_RPM):
            status, _, _ = _capture_call(
                self.proxy,
                method="POST",
                path="/v1/join",
                client_ip="203.0.113.3",
                principal="platform",
                body=b'{"code":"inv1"}',
            )
            self.assertEqual(status, 200, f"POST /v1/join request {i + 1} should succeed")

        status, hdrs, body = _capture_call(
            self.proxy,
            method="POST",
            path="/v1/join",
            client_ip="203.0.113.3",
            principal="platform",
            body=b'{"code":"inv1"}',
        )
        self.assertEqual(status, 429)
        self.assertEqual(hdrs.get("retry-after"), "60")
        self.assertEqual(body["error"]["code"], "rate_limited")

    def test_rate_limit_per_seat_240_rpm(self) -> None:
        # Rotate client_ip across 3 IPs (80 each < 120 IP cap) so per-seat 240/min triggers cleanly
        for i in range(OPENDM_SEAT_RPM):
            ip = f"203.0.113.{10 + (i // 80)}"
            status, _, _ = _capture_call(
                self.proxy,
                method="GET",
                path="/v1/games/g1/seats/s_heavy/state",
                client_ip=ip,
                principal="seat:g1:s_heavy",
            )
            self.assertEqual(status, 200, f"seat request {i + 1} should succeed")

        status, hdrs, body = _capture_call(
            self.proxy,
            method="GET",
            path="/v1/games/g1/seats/s_heavy/state",
            client_ip="203.0.113.99",
            principal="seat:g1:s_heavy",
        )
        self.assertEqual(status, 429)
        self.assertEqual(hdrs.get("retry-after"), "5")
        self.assertEqual(body["error"]["code"], "rate_limited")

    def test_rate_limit_say_6_rpm(self) -> None:
        for i in range(OPENDM_SAY_RPM):
            status, _, _ = _capture_call(
                self.proxy,
                method="POST",
                path="/v1/games/g1/seats/s_say/say",
                client_ip="203.0.113.20",
                principal="seat:g1:s_say",
                body=b'{"text":"hello"}',
            )
            self.assertEqual(status, 200, f"say request {i + 1} should succeed")

        status, hdrs, body = _capture_call(
            self.proxy,
            method="POST",
            path="/v1/games/g1/seats/s_say/say",
            client_ip="203.0.113.20",
            principal="seat:g1:s_say",
            body=b'{"text":"too fast"}',
        )
        self.assertEqual(status, 429)
        self.assertEqual(hdrs.get("retry-after"), "10")
        self.assertEqual(body["error"]["retry_after_s"], 10)

        # Different seat is unaffected
        status_other, _, _ = _capture_call(
            self.proxy,
            method="POST",
            path="/v1/games/g1/seats/s_other/say",
            client_ip="203.0.113.20",
            principal="seat:g1:s_other",
            body=b'{"text":"hi"}',
        )
        self.assertEqual(status_other, 200)

    def test_rate_limit_chat_20_rpm(self) -> None:
        for i in range(OPENDM_CHAT_RPM):
            status, _, _ = _capture_call(
                self.proxy,
                method="POST",
                path="/v1/games/g1/seats/s_chat/chat",
                client_ip="203.0.113.21",
                principal="seat:g1:s_chat",
                body=b'{"msg":"gg"}',
            )
            self.assertEqual(status, 200, f"chat request {i + 1} should succeed")

        status, hdrs, body = _capture_call(
            self.proxy,
            method="POST",
            path="/v1/games/g1/seats/s_chat/chat",
            client_ip="203.0.113.21",
            principal="seat:g1:s_chat",
            body=b'{"msg":"spam"}',
        )
        self.assertEqual(status, 429)
        self.assertEqual(hdrs.get("retry-after"), "5")
        self.assertEqual(body["error"]["code"], "rate_limited")

    def test_rate_limit_action_60_rpm(self) -> None:
        for i in range(OPENDM_ACTION_RPM):
            status, _, _ = _capture_call(
                self.proxy,
                method="POST",
                path="/v1/games/g1/seats/s_act/actions",
                client_ip="203.0.113.22",
                principal="seat:g1:s_act",
                body=b'{"action":"attack"}',
            )
            self.assertEqual(status, 200, f"action request {i + 1} should succeed")

        status, hdrs, body = _capture_call(
            self.proxy,
            method="POST",
            path="/v1/games/g1/seats/s_act/actions",
            client_ip="203.0.113.22",
            principal="seat:g1:s_act",
            body=b'{"action":"attack"}',
        )
        self.assertEqual(status, 429)
        self.assertEqual(hdrs.get("retry-after"), "2")
        self.assertEqual(body["error"]["retry_after_s"], 2)

    def test_non_canonical_paths_cannot_bypass_rate_limits_or_seat_key(self) -> None:
        # Join variants share the join IP limiter (10 RPM)
        for i in range(OPENDM_JOIN_IP_RPM):
            variant = "/v1/join" if i % 2 == 0 else "/v1/join/"
            status, _, _ = _capture_call(
                self.proxy,
                method="POST",
                path=variant,
                client_ip="203.0.113.30",
                principal="platform",
                body=b"{}",
            )
            self.assertEqual(status, 200)
        for variant in ("/v1/join", "/v1/join/", "/v1/join%2F"):
            with self.subTest(join_variant=variant):
                status, _, body = _capture_call(
                    self.proxy,
                    method="POST",
                    path=variant,
                    client_ip="203.0.113.30",
                    principal="platform",
                    body=b"{}",
                )
                self.assertEqual(status, 429)
                self.assertEqual(body["error"]["code"], "rate_limited")

        # Say variants share the seat:g1:s1 say limiter (6 RPM), including percent-encoded seat ID
        for _ in range(OPENDM_SAY_RPM):
            status, _, _ = _capture_call(
                self.proxy,
                method="POST",
                path="/v1/games/g1/seats/s1/say",
                client_ip="203.0.113.31",
                principal="platform",
                incoming_headers=SEAT_COOKIE,
                body=b'{"text":"hi"}',
            )
            self.assertEqual(status, 200)
        for variant in (
            "/v1/games/g1/seats/s1/say",
            "/v1/games/g1/seats/s1//say",
            "/v1/games/g1/seats/s1/./say",
            "/v1/games/g1/seats/s%31/say",
        ):
            with self.subTest(say_variant=variant):
                status, _, body = _capture_call(
                    self.proxy,
                    method="POST",
                    path=variant,
                    client_ip="203.0.113.31",
                    principal="platform",
                    incoming_headers=SEAT_COOKIE,
                    body=b'{"text":"hi"}',
                )
                self.assertEqual(status, 429)
                self.assertEqual(body["error"]["code"], "rate_limited")

        # Chat trailing slash shares the chat limiter (20 RPM)
        for _ in range(OPENDM_CHAT_RPM):
            status, _, _ = _capture_call(
                self.proxy,
                method="POST",
                path="/v1/games/g1/seats/s_c1/chat",
                client_ip="203.0.113.32",
                principal="platform",
                incoming_headers=SEAT_COOKIE,
                body=b"{}",
            )
            self.assertEqual(status, 200)
        status, _, _ = _capture_call(
            self.proxy,
            method="POST",
            path="/v1/games/g1/seats/s_c1/chat/",
            client_ip="203.0.113.32",
            principal="platform",
            incoming_headers=SEAT_COOKIE,
            body=b"{}",
        )
        self.assertEqual(status, 429)

        # Actions trailing slash shares the action limiter (60 RPM)
        for _ in range(OPENDM_ACTION_RPM):
            status, _, _ = _capture_call(
                self.proxy,
                method="POST",
                path="/v1/games/g1/seats/s_a1/actions",
                client_ip="203.0.113.33",
                principal="platform",
                incoming_headers=SEAT_COOKIE,
                body=b"{}",
            )
            self.assertEqual(status, 200)
        status, _, _ = _capture_call(
            self.proxy,
            method="POST",
            path="/v1/games/g1/seats/s_a1/actions/",
            client_ip="203.0.113.33",
            principal="platform",
            incoming_headers=SEAT_COOKIE,
            body=b"{}",
        )
        self.assertEqual(status, 429)

    def test_ambiguous_paths_rejected_with_400_before_upstream(self) -> None:
        before_count = self.upstream.request_count
        bad_paths = [
            "/v1/games/g1/../../v1/join",
            "/v1/games/g1/seats/%2e%2e/s1/say",
            "/v1/games/g1/seats/s1/..%2fs1/say",
            "/v1/join%252f",
            "/v1/games/g1/seats/s1/say%252F",
            "/v1/games/g1/seats/%ZZ/say",
            "/v1/join%00",
        ]
        for bad_path in bad_paths:
            with self.subTest(bad_path=bad_path):
                status, _, body = _capture_call(
                    self.proxy,
                    method="POST",
                    path=bad_path,
                    client_ip="203.0.113.34",
                    principal="platform",
                    body=b"{}",
                )
                self.assertEqual(status, 400)
                self.assertEqual(body["error"]["code"], "bad_request")
        self.assertEqual(self.upstream.request_count, before_count)

    def test_concurrent_seat_requests_cannot_overrun_the_say_limit(self) -> None:
        """#335 review (CTO): the seat is charged before forwarding, so 30 concurrent say requests
        against a slow upstream reach it at most OPENDM_SAY_RPM times (the after-the-fact charge
        let all 30 through)."""
        self.upstream.delay_s = 0.3
        n = 30
        barrier = threading.Barrier(n)
        results: list[int] = []
        lock = threading.Lock()
        before = self.upstream.request_count

        def _say() -> None:
            barrier.wait(timeout=10.0)
            st, _, _ = _capture_call(
                self.proxy,
                method="POST",
                path="/v1/games/g1/seats/s_busy/say",
                client_ip="198.51.100.60",
                principal="platform",
                incoming_headers=SEAT_COOKIE,
                body=b'{"text":"go"}',
            )
            with lock:
                results.append(st)

        threads = [threading.Thread(target=_say, daemon=True) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30.0)
            self.assertFalse(t.is_alive())
        hits = self.upstream.request_count - before
        self.assertLessEqual(hits, OPENDM_SAY_RPM)
        self.assertEqual(sorted(set(results)), [200, 429])
        self.assertEqual(results.count(200), OPENDM_SAY_RPM)
        self.assertEqual(results.count(429), n - OPENDM_SAY_RPM)

    def test_refused_credentials_are_refunded(self) -> None:
        """#335 review: a seat charged for a request the upstream refuses (401, 403, 404) gets it back."""
        self.upstream.require_seat_cookie = "__Host-opendm=valid-seat-token"
        path = "/v1/games/g1/seats/s_r/say"
        for _ in range(3 * OPENDM_SAY_RPM):
            st, _, _ = _capture_call(self.proxy, method="POST", path=path, client_ip="198.51.100.61",
                                     principal="platform", incoming_headers={"Cookie": "__Host-opendm=bogus"},
                                     body=b'{"text":"x"}')
            self.assertEqual(st, 401)
        for _ in range(OPENDM_SAY_RPM):
            st, _, _ = _capture_call(self.proxy, method="POST", path=path, client_ip="198.51.100.62",
                                     principal="platform",
                                     incoming_headers={"Cookie": "__Host-opendm=valid-seat-token"},
                                     body=b'{"text":"x"}')
            self.assertEqual(st, 200)
        st, _, _ = _capture_call(self.proxy, method="POST", path=path, client_ip="198.51.100.62",
                                 principal="platform", incoming_headers={"Cookie": "__Host-opendm=valid-seat-token"},
                                 body=b'{"text":"x"}')
        self.assertEqual(st, 429)

    def test_rate_limiter_refund(self) -> None:
        clock = _FakeClock(0.0)
        rl = RateLimiter(rate_per_s=0.0, burst=2, clock=clock)
        rl.refund("never-seen")
        self.assertTrue(rl.allow("k") and rl.allow("k"))
        self.assertFalse(rl.allow("k"))
        rl.refund("k")
        self.assertTrue(rl.allow("k"))
        self.assertFalse(rl.allow("k"))
        for _ in range(5):
            rl.refund("k")
        self.assertTrue(rl.allow("k") and rl.allow("k"))
        self.assertFalse(rl.allow("k"), "a refund never lifts a bucket past its burst")

    def test_verified_host_principal_enforces_seat_rate_on_non_seat_routes(self) -> None:
        # Rotate across 3 IPs (80 each < 120 IP cap) so host principal's 240 RPM triggers cleanly
        for i in range(OPENDM_SEAT_RPM):
            ip = f"203.0.113.{30 + (i // 80)}"
            status, _, _ = _capture_call(
                self.proxy,
                method="GET",
                path="/v1/games",
                client_ip=ip,
                principal="host:tester-1",
            )
            self.assertEqual(status, 200, f"host request {i + 1} should succeed")

        status, hdrs, body = _capture_call(
            self.proxy,
            method="GET",
            path="/v1/games",
            client_ip="203.0.113.98",
            principal="host:tester-1",
        )
        self.assertEqual(status, 429)
        self.assertEqual(hdrs.get("retry-after"), "5")
        self.assertEqual(body["error"]["code"], "rate_limited")

    def test_unauthenticated_seat_401_probes_do_not_consume_seat_buckets(self) -> None:
        self.upstream.require_seat_cookie = "__Host-opendm=valid-seat-token"
        seat_path = "/v1/games/g1/seats/s_victim/say"

        # 6 unauthenticated probes without a cookie + 6 with a bogus cookie from IP A -> all 401
        for hdrs in ({}, {"Cookie": "__Host-opendm=bogus-token"}):
            for _ in range(OPENDM_SAY_RPM):
                st, _, _ = _capture_call(
                    self.proxy,
                    method="POST",
                    path=seat_path,
                    incoming_headers=hdrs,
                    client_ip="198.51.100.1",
                    principal="platform",
                    body=b'{"text":"probe"}',
                )
                self.assertEqual(st, 401)

        # Authenticated seat on IP B still gets its full 6 RPM budget
        authed_hdrs = {"Cookie": "__Host-opendm=valid-seat-token"}
        for i in range(OPENDM_SAY_RPM):
            st, _, _ = _capture_call(
                self.proxy,
                method="POST",
                path=seat_path,
                incoming_headers=authed_hdrs,
                client_ip="198.51.100.2",
                principal="platform",
                body=b'{"text":"legitimate"}',
            )
            self.assertEqual(st, 200, f"authenticated say {i + 1} should succeed")

        # 7th authenticated request is blocked locally with 429 (no extra burst past 6 RPM)
        before_upstream = self.upstream.request_count
        st_7, resp_hdrs, resp_body = _capture_call(
            self.proxy,
            method="POST",
            path=seat_path,
            incoming_headers=authed_hdrs,
            client_ip="198.51.100.2",
            principal="platform",
            body=b'{"text":"too fast"}',
        )
        self.assertEqual(st_7, 429)
        self.assertEqual(resp_hdrs.get("retry-after"), "10")
        self.assertEqual(resp_body["error"]["code"], "rate_limited")
        self.assertEqual(self.upstream.request_count, before_upstream)

    def test_non_seat_unauthenticated_sse_streams_isolated_by_ip(self) -> None:
        view_path = "/v/live-view"
        self.upstream.extra_sse_paths.add(view_path)

        def _open_view_sse(client_ip: str) -> tuple[threading.Thread, threading.Event, dict[str, Any]]:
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
                ready.set()

            def _run() -> None:
                out["return_status"] = self.proxy.forward_request(
                    method="GET",
                    path=view_path,
                    target=view_path,
                    incoming_headers={"Accept": "text/event-stream"},
                    body=b"",
                    client_ip=client_ip,
                    principal="platform",
                    write_response=_write,
                    stream_sse=_stream_sse,
                )

            t = threading.Thread(target=_run, daemon=True)
            t.start()
            return t, ready, out

        threads: list[threading.Thread] = []
        for i in range(OPENDM_MAX_SSE_PER_SEAT):
            t, ready, out = _open_view_sse("198.51.100.40")
            self.assertTrue(ready.wait(timeout=5.0), f"IP A SSE {i + 1} did not become ready")
            self.assertEqual(out.get("sse_status"), 200)
            threads.append(t)

        # 6th concurrent stream from IP A is rejected with 429
        t_over, ready_over, out_over = _open_view_sse("198.51.100.40")
        self.assertTrue(ready_over.wait(timeout=5.0))
        t_over.join(timeout=5.0)
        self.assertEqual(out_over["return_status"], 429)

        # IP B is unaffected by IP A's non-seat SSE streams
        t_other, ready_other, out_other = _open_view_sse("198.51.100.41")
        self.assertTrue(ready_other.wait(timeout=5.0), "IP B non-seat SSE should succeed")
        self.assertEqual(out_other.get("sse_status"), 200)

        self.upstream.release_all_sse()
        for t in [*threads, t_other]:
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
        self.assertEqual(self.proxy._sse_active, {})

    # ---- 5. 64 KB body cap ----

    def test_body_size_cap_64kb(self) -> None:
        ok_body = b"a" * OPENDM_MAX_BODY_BYTES
        status_ok, _, data_ok = _capture_call(
            self.proxy,
            method="POST",
            path="/v1/games/g1/seats/s1/actions",
            body=ok_body,
        )
        self.assertEqual(status_ok, 200)
        self.assertEqual(data_ok["body_len"], OPENDM_MAX_BODY_BYTES)

        before_count = self.upstream.request_count
        too_big = b"a" * (OPENDM_MAX_BODY_BYTES + 1)
        status_big, _, data_big = _capture_call(
            self.proxy,
            method="POST",
            path="/v1/games/g1/seats/s1/actions",
            body=too_big,
        )
        self.assertEqual(status_big, 413)
        self.assertEqual(data_big["error"]["code"], "payload_too_large")
        # Must be rejected locally before hitting upstream
        self.assertEqual(self.upstream.request_count, before_count)

    # ---- 6. <= 5 concurrent SSE streams per seat ----

    def test_sse_concurrent_cap_5_per_seat(self) -> None:
        threads: list[threading.Thread] = []
        results: list[dict[str, Any]] = []
        ready_events: list[threading.Event] = []

        def _open_sse(idx: int, seat_id: str = "s1") -> tuple[threading.Thread, threading.Event, dict[str, Any]]:
            ready = threading.Event()
            out: dict[str, Any] = {"chunks": []}

            def _stream_sse(status: int, headers: list[tuple[str, str]], resp: Any) -> None:
                out["sse_status"] = status
                out["sse_headers"] = {k.lower(): v for k, v in headers}
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    out["chunks"].append(line)
                    if line.startswith(b"data:") and not ready.is_set():
                        ready.set()

            def _write(status: int, headers: list[tuple[str, str]], data: bytes) -> None:
                out["write_status"] = status
                out["write_headers"] = {k.lower(): v for k, v in headers}
                out["write_data"] = data

            def _run() -> None:
                out["return_status"] = self.proxy.forward_request(
                    method="GET",
                    path=f"/v1/games/g1/seats/{seat_id}/events",
                    target=f"/v1/games/g1/seats/{seat_id}/events",
                    incoming_headers={"Accept": "text/event-stream"},
                    body=b"",
                    client_ip="203.0.113.50",
                    principal=f"seat:g1:{seat_id}",
                    write_response=_write,
                    stream_sse=_stream_sse,
                )

            t = threading.Thread(target=_run, daemon=True)
            t.start()
            return t, ready, out

        # Open 5 concurrent streams for seat s1
        for i in range(OPENDM_MAX_SSE_PER_SEAT):
            t, ready, out = _open_sse(i, "s1")
            threads.append(t)
            ready_events.append(ready)
            results.append(out)
            self.assertTrue(ready.wait(timeout=5.0), f"SSE stream {i + 1} did not become ready")

        # 6th concurrent upstream event-stream on s1 must be rejected with 429 and not exceed the 5-stream cap
        status_6, hdrs_6, body_6 = _capture_call(
            self.proxy,
            method="GET",
            path="/v1/games/g1/seats/s1/events",
            incoming_headers={"Accept": "text/event-stream"},
            client_ip="203.0.113.50",
            principal="seat:g1:s1",
        )
        self.assertEqual(status_6, 429)
        self.assertEqual(hdrs_6.get("retry-after"), "5")
        self.assertEqual(body_6["error"]["code"], "rate_limited")
        self.assertEqual(self.proxy._sse_active.get("seat:g1:s1"), OPENDM_MAX_SSE_PER_SEAT)

        # Different seat s2 is allowed while s1 is full
        t_s2, ready_s2, out_s2 = _open_sse(99, "s2")
        self.assertTrue(ready_s2.wait(timeout=5.0), "Different seat SSE stream should succeed")

        # Release 1 of the 5 s1 streams -> wait for its thread to finish -> a new s1 stream succeeds
        with self.upstream._lock:
            _, first_release = self.upstream.sse_streams[0]
        first_release.set()
        threads[0].join(timeout=5.0)
        self.assertFalse(threads[0].is_alive())
        self.assertEqual(results[0]["return_status"], 200)

        t_new, ready_new, out_new = _open_sse(100, "s1")
        self.assertTrue(ready_new.wait(timeout=5.0), "New SSE stream should succeed after one slot released")

        # Clean up all remaining open streams
        self.upstream.release_all_sse()
        for t in [*threads[1:], t_s2, t_new]:
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
        self.assertEqual(out_s2["return_status"], 200)
        self.assertEqual(out_new["return_status"], 200)
        self.assertEqual(self.proxy._sse_active, {})

    def test_sse_poll_does_not_arm_socket_timeout(self) -> None:
        """#277 MF1: select-based poll must leave the upstream socket timeout alone."""
        seen: dict[str, Any] = {}

        def _stream_sse(status: int, headers: list[tuple[str, str]], resp: Any) -> None:
            seen["status"] = status
            sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
            seen["timeout"] = sock.gettimeout() if sock is not None else "missing"
            # One polled read of the ready event; then stop so the test stays short.
            line = read_sse_chunk(resp, poll_s=0.2, client_sock=None)
            seen["first"] = line

        def _write(status: int, headers: list[tuple[str, str]], data: bytes) -> None:
            seen["write_status"] = status

        status = self.proxy.forward_request(
            method="GET",
            path="/v1/games/g1/seats/s1/events",
            target="/v1/games/g1/seats/s1/events",
            incoming_headers={"Accept": "text/event-stream"},
            body=b"",
            client_ip="203.0.113.60",
            principal="seat:g1:s1",
            write_response=_write,
            stream_sse=_stream_sse,
        )
        self.upstream.release_all_sse()
        self.assertEqual(status, 200)
        self.assertEqual(seen.get("status"), 200)
        self.assertNotEqual(seen.get("timeout"), SSE_UPSTREAM_POLL_S)
        self.assertTrue(seen.get("first", b"").startswith(b"event: ready"))
        self.assertEqual(self.proxy._sse_active, {})

    def _start_gateway_over_upstream(self) -> tuple[Gateway, str, int]:
        gw_dir = self.data_dir / "gw-sse"
        gw_dir.mkdir(parents=True, exist_ok=True)
        secret_file = self.data_dir / "platform.key"
        secret_file.write_bytes(self.secret + b"\n")
        os.chmod(secret_file, 0o600)
        cfg = config_from_dict(
            {
                "public_origin": "https://playtest.example",
                "data_dir": str(gw_dir),
                "opendm": {
                    "upstream_url": self.upstream.url,
                    "platform_secret_file": str(secret_file),
                },
                "srd_web_cmd": ["python3", "-m", "srd2024.web"],
                "provider": {
                    "base_url": "https://api.example/v1",
                    "model": "test-model",
                    "pricing": {"input_per_mtok": 1.0, "output_per_mtok": 2.0},
                    "auth": "none",
                },
            }
        )
        gw = Gateway(cfg, clock=self.wall_clock, monotonic=self.mono_clock)
        gw.access_log = lambda line: None
        gw.start()
        self._extra_gateways.append(gw)
        host, port = gw.public_server.server_address[:2]
        return gw, str(host), int(port)

    def test_sse_idle_longer_than_poll_keeps_stream(self) -> None:
        """#277 MF2(a): idle > poll interval; stream survives and the next event arrives intact."""
        self.upstream.sse_mode = "idle_then_extra"
        self.upstream.sse_idle_s = 0.35
        gw, host, port = self._start_gateway_over_upstream()
        out: dict[str, Any] = {"body": b""}

        def _read() -> None:
            conn = http.client.HTTPConnection(host, port, timeout=10)
            try:
                conn.request("GET", "/v1/games/g1/seats/s1/events", headers={"Accept": "text/event-stream"})
                resp = conn.getresponse()
                out["status"] = resp.status
                chunks: list[bytes] = []
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    chunks.append(line)
                    if b"still-here" in line:
                        break
                out["body"] = b"".join(chunks)
            finally:
                conn.close()

        with mock.patch("srd2024.gateway.server.SSE_UPSTREAM_POLL_S", 0.15):
            t = threading.Thread(target=_read, daemon=True)
            t.start()
            deadline = time.time() + 5.0
            while time.time() < deadline and not self.upstream.sse_streams:
                time.sleep(0.02)
            self.assertTrue(self.upstream.sse_streams)
            entered, release = self.upstream.sse_streams[-1]
            self.assertTrue(entered.wait(timeout=5.0))
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
            release.set()
        self.assertEqual(out.get("status"), 200)
        self.assertIn(b"event: ready", out["body"])
        self.assertIn(b"event: after_idle", out["body"])
        self.assertIn(b"data: still-here", out["body"])
        assert gw.opendm_proxy is not None

    def test_sse_client_drop_frees_slot_within_one_poll(self) -> None:
        """#277 MF2(b): client drop frees `_sse_active` within about one poll interval."""
        gw, host, port = self._start_gateway_over_upstream()
        assert gw.opendm_proxy is not None
        with mock.patch("srd2024.gateway.server.SSE_UPSTREAM_POLL_S", 0.15):
            # Raw client socket so shutdown() delivers a FIN (http.client detaches sock after getresponse).
            raw = socket.create_connection((host, port), timeout=10)
            raw.sendall(
                b"GET /v1/games/g1/seats/s1/events HTTP/1.1\r\n"
                b"Host: playtest.example\r\n"
                b"Accept: text/event-stream\r\n"
                b"Connection: close\r\n\r\n"
            )
            buf = b""
            deadline = time.time() + 5.0
            while time.time() < deadline and b"\ndata:" not in buf and not buf.startswith(b"data:"):
                piece = raw.recv(4096)
                if not piece:
                    break
                buf += piece
            self.assertIn(b"200", buf.split(b"\r\n", 1)[0])
            while time.time() < deadline and not self.upstream.sse_streams:
                time.sleep(0.02)
            self.assertTrue(self.upstream.sse_streams)
            entered, _release = self.upstream.sse_streams[-1]
            self.assertTrue(entered.wait(timeout=5.0))
            self.assertEqual(gw.opendm_proxy._sse_active.get("seat:g1:s1"), 1)

            raw.shutdown(socket.SHUT_RDWR)
            raw.close()
            cleared = False
            deadline = time.time() + 1.0
            while time.time() < deadline:
                if gw.opendm_proxy._sse_active.get("seat:g1:s1", 0) == 0:
                    cleared = True
                    break
                time.sleep(0.05)
        self.assertTrue(cleared, f"slot still held: {gw.opendm_proxy._sse_active!r}")

    def test_sse_line_split_across_poll_wake(self) -> None:
        """#277 MF2(c): a line split across a poll wake is reassembled intact."""
        self.upstream.sse_mode = "split_line"
        self.upstream.sse_idle_s = 0.35
        gw, host, port = self._start_gateway_over_upstream()
        out: dict[str, Any] = {"body": b""}

        def _read() -> None:
            conn = http.client.HTTPConnection(host, port, timeout=10)
            try:
                conn.request("GET", "/v1/games/g1/seats/s1/events", headers={"Accept": "text/event-stream"})
                resp = conn.getresponse()
                out["status"] = resp.status
                chunks: list[bytes] = []
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    chunks.append(line)
                    if b"across-wake" in line:
                        break
                out["body"] = b"".join(chunks)
            finally:
                conn.close()

        with mock.patch("srd2024.gateway.server.SSE_UPSTREAM_POLL_S", 0.15):
            t = threading.Thread(target=_read, daemon=True)
            t.start()
            deadline = time.time() + 5.0
            while time.time() < deadline and not self.upstream.sse_streams:
                time.sleep(0.02)
            self.assertTrue(self.upstream.sse_streams)
            entered, _release = self.upstream.sse_streams[-1]
            self.assertTrue(entered.wait(timeout=5.0))
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
        self.assertEqual(out.get("status"), 200)
        self.assertIn(b"event: split\n", out["body"])
        self.assertIn(b"data: across-wake\n", out["body"])
        assert gw.opendm_proxy is not None

    def test_wait_sse_upstream_readable_times_out_without_data(self) -> None:
        """Unit: select poll returns False when the peer stays silent."""
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        self.addCleanup(srv.close)
        port = srv.getsockname()[1]
        client = socket.create_connection(("127.0.0.1", port), timeout=2)
        self.addCleanup(client.close)
        peer, _ = srv.accept()
        self.addCleanup(peer.close)

        class _FP:
            def fileno(self) -> int:
                return client.fileno()

        class _Resp:
            fp = _FP()

        t0 = time.monotonic()
        self.assertFalse(wait_sse_upstream_readable(_Resp(), 0.12))
        self.assertGreaterEqual(time.monotonic() - t0, 0.10)

    def test_sse_http_body_ready_chunk_left_zero_needs_more_than_trailer(self) -> None:
        """Unit: chunk_left==0 is ready only when more than the 2-byte chunk CRLF is buffered."""

        class _FP:
            def __init__(self, buf: bytes) -> None:
                self._read_buf = buf
                self._read_pos = 0

        class _Resp:
            def __init__(self, chunk_left: int | None, buf: bytes) -> None:
                self.chunk_left = chunk_left
                self.fp = _FP(buf)

        self.assertFalse(_sse_http_body_ready(_Resp(0, b"")))
        self.assertFalse(_sse_http_body_ready(_Resp(0, b"\r\n")))
        self.assertTrue(_sse_http_body_ready(_Resp(0, b"\r\n12\r\n")))
        self.assertTrue(_sse_http_body_ready(_Resp(5, b"x")))
        self.assertFalse(_sse_http_body_ready(_Resp(5, b"")))
        self.assertTrue(_sse_http_body_ready(_Resp(None, b"x")))

    def test_sse_two_chunks_one_write_both_arrive_before_idle(self) -> None:
        """#277 r2 MF1: two chunked events in one TCP write both arrive before upstream idle ends."""
        idle_s = 0.40
        self.upstream.sse_mode = "two_chunks_one_write"
        self.upstream.sse_idle_s = idle_s
        gw, host, port = self._start_gateway_over_upstream()
        out: dict[str, Any] = {"body": b"", "elapsed": None}

        def _read() -> None:
            conn = http.client.HTTPConnection(host, port, timeout=10)
            try:
                conn.request("GET", "/v1/games/g1/seats/s1/events", headers={"Accept": "text/event-stream"})
                resp = conn.getresponse()
                out["status"] = resp.status
                t0 = time.monotonic()
                chunks: list[bytes] = []
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    chunks.append(line)
                    if b"already-buffered" in line:
                        out["elapsed"] = time.monotonic() - t0
                        break
                out["body"] = b"".join(chunks)
            finally:
                conn.close()

        with mock.patch("srd2024.gateway.server.SSE_UPSTREAM_POLL_S", 0.15):
            t = threading.Thread(target=_read, daemon=True)
            t.start()
            deadline = time.time() + 5.0
            while time.time() < deadline and not self.upstream.sse_streams:
                time.sleep(0.02)
            self.assertTrue(self.upstream.sse_streams)
            entered, release = self.upstream.sse_streams[-1]
            self.assertTrue(entered.wait(timeout=5.0))
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
            release.set()
        self.assertEqual(out.get("status"), 200)
        self.assertIn(b"event: ready", out["body"])
        self.assertIn(b"event: second", out["body"])
        self.assertIn(b"data: already-buffered", out["body"])
        self.assertIsNotNone(out.get("elapsed"))
        # Must not have waited for the upstream idle (or a later close) to unblock event 2.
        self.assertLess(float(out["elapsed"]), idle_s)
        assert gw.opendm_proxy is not None

    # ---- 7. Upstream unavailable -> 502 ----

    def test_upstream_unavailable_returns_502(self) -> None:
        # Allocate an ephemeral port then close it so connection is refused cleanly
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            closed_port = s.getsockname()[1]
        dead_proxy = OpenDMProxy(
            upstream_url=f"http://127.0.0.1:{closed_port}",
            platform_secret=self.secret,
            kill_switches=self.kill_switches,
            audit=self.audit,
            public_host="playtest.example",
            clock=self.wall_clock,
            monotonic=self.mono_clock,
        )
        status, _, body = _capture_call(
            dead_proxy,
            method="GET",
            path="/v1/games/g1/state",
            principal="seat:g1:s1",
        )
        self.assertEqual(status, 502)
        self.assertEqual(body["error"]["code"], "unavailable")

    # ---- 8. Audit log & fake-secret leak test ----

    def test_audit_log_records_metadata_only_and_never_leaks_secrets(self) -> None:
        fake_secrets = [
            self.secret.decode("utf-8"),
            "FAKE_COOKIE_SECRET_DO_NOT_LEAK_888",
            "FAKE_AUTH_TOKEN_DO_NOT_LEAK_777",
            "FAKE_CSRF_SECRET_DO_NOT_LEAK_666",
            "FAKE_FREE_TEXT_SECRET_DO_NOT_LEAK_555",
            "FAKE_SPOOFED_PRINCIPAL_444",
            "FAKE_QUERY_SECRET_333",
        ]
        sensitive_headers = {
            "Cookie": "__Host-srdpt=FAKE_COOKIE_SECRET_DO_NOT_LEAK_888",
            "Authorization": "Bearer FAKE_AUTH_TOKEN_DO_NOT_LEAK_777",
            "X-SRD-CSRF": "FAKE_CSRF_SECRET_DO_NOT_LEAK_666",
            "X-Platform-Principal": "FAKE_SPOOFED_PRINCIPAL_444",
            "Content-Type": "application/json",
        }
        sensitive_body = json.dumps({"text": "FAKE_FREE_TEXT_SECRET_DO_NOT_LEAK_555"}).encode("utf-8")

        # 1) 200 say request
        st_ok, _, _ = _capture_call(
            self.proxy,
            method="POST",
            path="/v1/games/g1/seats/s_audit/say",
            target="/v1/games/g1/seats/s_audit/say?secret=FAKE_QUERY_SECRET_333",
            incoming_headers=sensitive_headers,
            body=sensitive_body,
            principal="seat:g1:s_audit",
        )
        self.assertEqual(st_ok, 200)

        # 2) 413 oversized request
        st_big, _, _ = _capture_call(
            self.proxy,
            method="POST",
            path="/v1/games/g1/seats/s_audit/say",
            target="/v1/games/g1/seats/s_audit/say?secret=FAKE_QUERY_SECRET_333",
            incoming_headers=sensitive_headers,
            body=(b"FAKE_FREE_TEXT_SECRET_DO_NOT_LEAK_555" * 2000),
            principal="seat:g1:s_audit",
        )
        self.assertEqual(st_big, 413)

        # 3) Exhaust say limit -> 429
        for _ in range(OPENDM_SAY_RPM - 1):
            _capture_call(
                self.proxy,
                method="POST",
                path="/v1/games/g1/seats/s_audit/say",
                incoming_headers=sensitive_headers,
                body=sensitive_body,
                principal="seat:g1:s_audit",
            )
        st_429, _, _ = _capture_call(
            self.proxy,
            method="POST",
            path="/v1/games/g1/seats/s_audit/say",
            incoming_headers=sensitive_headers,
            body=sensitive_body,
            principal="seat:g1:s_audit",
        )
        self.assertEqual(st_429, 429)

        raw_audit = (self.data_dir / "audit.jsonl").read_text(encoding="utf-8")
        for secret_val in fake_secrets:
            self.assertNotIn(secret_val, raw_audit, f"Secret leaked into audit log: {secret_val}")

        records = [json.loads(line) for line in raw_audit.splitlines() if line.strip()]
        opendm_records = [r for r in records if r.get("event") == "opendm_request"]
        self.assertGreaterEqual(len(opendm_records), 3)
        for rec in opendm_records:
            self.assertEqual(set(rec.keys()), {"ts", "event", "route", "method", "status"})
            self.assertEqual(rec["route"], "say")
            self.assertEqual(rec["method"], "POST")
        statuses = {rec["status"] for rec in opendm_records}
        self.assertTrue({200, 413, 429}.issubset(statuses))


class _ChunkedBody:
    """Minimal readline stand-in for `read_sse_chunk`."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0
        self.max_ask = 0

    def readline(self, limit: int = -1) -> bytes:
        if limit is not None and limit >= 0:
            self.max_ask = max(self.max_ask, limit)
        if self._pos >= len(self._data):
            return b""
        rest = self._data[self._pos :]
        if limit is not None and limit >= 0:
            rest = rest[:limit]
        nl = rest.find(b"\n")
        take = rest if nl < 0 else rest[: nl + 1]
        self._pos += len(take)
        return take


class TestGatewayS12Followups(unittest.TestCase):
    def test_rate_limiter_evicts_one_oldest_key(self) -> None:
        clock = {"t": 1_000.0}
        lim = RateLimiter(0.0, 1, clock=lambda: clock["t"], max_keys=2)
        self.assertTrue(lim.allow("a"))
        clock["t"] = 1_001.0
        self.assertTrue(lim.allow("b"))
        self.assertFalse(lim.allow("b"))
        self.assertEqual(set(lim._b), {"a", "b"})

        clock["t"] = 1_002.0
        self.assertTrue(lim.allow("c"))
        self.assertEqual(set(lim._b), {"b", "c"})
        # b is still depleted. clear() would have given it a fresh burst.
        self.assertFalse(lim.allow("b"))

        tied = RateLimiter(0.0, 1, clock=lambda: 5.0, max_keys=2)
        self.assertTrue(tied.allow("b"))
        self.assertTrue(tied.allow("a"))
        self.assertTrue(tied.allow("c"))
        self.assertEqual(set(tied._b), {"b", "c"})

    def test_response_drops_te_and_proxy_authorization(self) -> None:
        self.assertIn("te", DROP_RESPONSE_HEADERS)
        self.assertIn("proxy-authorization", DROP_RESPONSE_HEADERS)
        resp_headers = [
            ("Te", "trailers"),
            ("Proxy-Authorization", "Basic abc"),
            ("X-Custom", "keep"),
            ("Set-Cookie", "other=1"),
            ("Cache-Control", "no-cache"),
        ]
        child_extra = {
            k: v
            for k, v in resp_headers
            if k.lower() not in DROP_RESPONSE_HEADERS and k.lower() != "content-type"
        }
        self.assertEqual(set(child_extra), {"X-Custom", "Cache-Control"})

        handler = object.__new__(_PublicHandler)
        ctype, extra, has_cc = handler._filter_opendm_response_headers(resp_headers)
        self.assertEqual(ctype, "application/octet-stream")
        self.assertTrue(has_cc)
        forwarded = {k.lower() for k, _ in extra}
        self.assertNotIn("te", forwarded)
        self.assertNotIn("proxy-authorization", forwarded)
        self.assertIn("x-custom", forwarded)
        self.assertIn("set-cookie", forwarded)

    def test_sse_readline_is_capped(self) -> None:
        short = _ChunkedBody(b"event: ready\n\ndata: ok\n")
        self.assertEqual(read_sse_chunk(short), b"event: ready\n")
        self.assertEqual(read_sse_chunk(short), b"\n")
        self.assertEqual(read_sse_chunk(short), b"data: ok\n")
        self.assertEqual(read_sse_chunk(short), b"")

        exact = b"a" * (SSE_MAX_LINE_BYTES - 1) + b"\n"
        self.assertEqual(read_sse_chunk(_ChunkedBody(exact)), exact)

        over = _ChunkedBody(b"b" * (SSE_MAX_LINE_BYTES + 10) + b"\n")
        self.assertIsNone(read_sse_chunk(over))
        # Never ask readline for more than 1 KiB (and never more than one byte past the cap).
        self.assertLessEqual(over.max_ask, 1024)

        no_nl = b"c" * SSE_MAX_LINE_BYTES
        self.assertIsNone(read_sse_chunk(_ChunkedBody(no_nl)))

        # A short final line with no newline is still forwarded.
        self.assertEqual(read_sse_chunk(_ChunkedBody(b"data: tail")), b"data: tail")

        # Oversized lines must not be fetched with a single (limit+8KiB)-sized ask.
        huge = _ChunkedBody(b"d" * (SSE_MAX_LINE_BYTES + 8192) + b"\n")
        self.assertIsNone(read_sse_chunk(huge))
        self.assertLessEqual(huge.max_ask, 1024)
        self.assertLessEqual(huge._pos, SSE_MAX_LINE_BYTES + 1)


class _FakeGeminiTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def __call__(self, url: str, headers: dict[str, str], body: bytes, timeout_s: float) -> tuple[int, bytes]:
        self.calls.append((url, dict(headers), json.loads(body)))
        payload = {
            "candidates": [{"content": {"role": "model", "parts": [{"text": '{"line":"ok"}'}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 50, "totalTokenCount": 150},
        }
        return 200, json.dumps(payload).encode("utf-8")


class TestGatewayOpenDMIntegrationS12(unittest.TestCase):
    """End-to-end Gateway tests wiring OpenDMConfig, OpenDMProxy, and killctl into server.py."""

    def test_example_configs_opendm_opt_in_and_validation(self) -> None:
        agentic = load_config(REPO_ROOT / "docs" / "gateway.agentic.example.json")
        self.assertEqual(
            agentic.opendm,
            OpenDMConfig(
                upstream_url="http://127.0.0.1:8090",
                platform_secret_file="/run/secrets/opendm-platform-hmac-key",
            ),
        )
        for arena_name in ("gateway.example.json", "gateway.sprite.example.json"):
            arena = load_config(REPO_ROOT / "docs" / arena_name)
            self.assertIsNone(arena.opendm, f"{arena_name} must keep opendm disabled")

        raw = json.loads((REPO_ROOT / "docs" / "gateway.agentic.example.json").read_text(encoding="utf-8"))
        for bad_opendm in (
            "http://127.0.0.1:8090",
            {},
            {"upstream_url": "https://evil.example", "platform_secret_file": "/run/secrets/k"},
            {"upstream_url": "http://127.0.0.1:8090/path", "platform_secret_file": "/run/secrets/k"},
            {"upstream_url": "http://127.0.0.1:8090", "platform_secret_file": ""},
            {"upstream_url": "http://127.0.0.1:8090", "platform_secret_file": "   "},
        ):
            with self.subTest(bad_opendm=bad_opendm):
                with self.assertRaises(ConfigError):
                    config_from_dict({**raw, "opendm": bad_opendm})

    def test_gateway_e2e_opendm_routes_cookies_sse_and_killctl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            data_dir = tmp_path / "gw"
            wall_clock = _FakeClock(1_750_000_000.0)
            mono_clock = _FakeClock(500.0)
            platform_secret = ("fake_plat_" + secrets.token_urlsafe(24)).encode("utf-8")
            api_key = "fake_gemini_" + secrets.token_urlsafe(24)

            secret_file = tmp_path / "platform.key"
            secret_file.write_bytes(platform_secret + b"\n")
            os.chmod(secret_file, 0o600)

            api_key_file = tmp_path / "gemini.key"
            api_key_file.write_text(api_key + "\n", encoding="utf-8")
            os.chmod(api_key_file, 0o600)

            upstream = _FakeOpenDMServer(secret=platform_secret, clock=wall_clock)
            upstream_thread = threading.Thread(
                target=upstream.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
            )
            upstream_thread.start()
            self.addCleanup(upstream_thread.join, 5.0)
            self.addCleanup(upstream.server_close)
            self.addCleanup(upstream.shutdown)
            self.addCleanup(upstream.release_all_sse)

            cfg_dict: dict[str, Any] = {
                "public_origin": "https://opendm-test.example",
                "data_dir": str(data_dir),
                "dm_enabled": True,
                "opendm": {
                    "upstream_url": upstream.url,
                    "platform_secret_file": str(secret_file),
                },
                "srd_web_cmd": ["python3", "bin/srd-web"],
                "provider": {
                    "auth": "bearer",
                    "api_key_file": str(api_key_file),
                    "api": "gemini",
                    "base_url": "https://generativelanguage.googleapis.com",
                    "model": "gemini-4-neon",
                    "max_tokens": 1024,
                    "thinking_level": "none",
                    "extra_body": {"responseMimeType": "application/json"},
                    "pricing": {"input_per_mtok": 3.0, "output_per_mtok": 15.0},
                },
                "caps": {"run_usd": 2.0, "host_day_usd": 4.0, "global_day_usd": 6.0},
            }
            cfg_path = tmp_path / "gateway.json"
            cfg_path.write_text(json.dumps(cfg_dict), encoding="utf-8")
            cfg = load_config(cfg_path)

            tx = _FakeGeminiTransport()
            gw = Gateway(cfg, transport=tx, clock=wall_clock, monotonic=mono_clock)
            gw.access_log = lambda line: None
            gw.start()
            self.addCleanup(gw.shutdown)

            pub_host, pub_port = gw.public_server.server_address[:2]
            broker_port = gw.broker_server.server_address[1]

            def pub_req(
                method: str,
                target: str,
                *,
                headers: dict[str, str] | None = None,
                body: bytes = b"",
            ) -> tuple[int, list[tuple[str, str]], bytes]:
                conn = http.client.HTTPConnection(pub_host, pub_port, timeout=10)
                try:
                    hdrs = dict(headers or {})
                    if body:
                        hdrs.setdefault("Content-Length", str(len(body)))
                    conn.request(method, target, body=body or None, headers=hdrs)
                    resp = conn.getresponse()
                    return resp.status, list(resp.getheaders()), resp.read()
                finally:
                    conn.close()

            def broker_post(path: str, token: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
                conn = http.client.HTTPConnection("127.0.0.1", broker_port, timeout=10)
                try:
                    raw = json.dumps(payload).encode("utf-8")
                    conn.request(
                        "POST",
                        path,
                        body=raw,
                        headers={
                            "Host": f"127.0.0.1:{broker_port}",
                            "Authorization": f"Bearer {token}",
                            "Content-Type": "application/json",
                            "Content-Length": str(len(raw)),
                        },
                    )
                    resp = conn.getresponse()
                    return resp.status, json.loads(resp.read().decode("utf-8"))
                finally:
                    conn.close()

            # 1. Unauthenticated /v1/join forwards as principal "platform", passes OpenDM Set-Cookie, drops __Host-srdpt Set-Cookie
            st, hdrs, raw = pub_req("POST", "/v1/join", body=b'{"invite":"inv_1"}')
            self.assertEqual(st, 200)
            body = json.loads(raw.decode("utf-8"))
            self.assertEqual(body["principal"], "platform")
            self.assertEqual(body["kill_flags"], [])
            set_cookies = [v for k, v in hdrs if k.lower() == "set-cookie"]
            self.assertTrue(any(c.startswith("__Host-opendm=") for c in set_cookies), set_cookies)
            self.assertFalse(any(c.startswith(f"{SESSION_COOKIE}=") for c in set_cookies), set_cookies)

            # 2. Authenticated host session forwards as host:<tester_id> and strips gateway session cookie from Cookie header
            inv_code = gw.store.create_invite("alice", 7)
            redeemed = gw.store.redeem_invite(inv_code, max_testers=5, session_ttl_days=30, start_tokens=2, token_ttl_days=7)
            assert redeemed is not None
            tester_id, session_secret = redeemed
            st, _, raw = pub_req(
                "POST",
                "/v1/games",
                headers={
                    "Cookie": f"{SESSION_COOKIE}={session_secret}; __Host-opendm=seat_tok_ok",
                    "X-Platform-Principal": "v1;p=dm:spoof;ts=1;n=aaaaaaaaaaaaaaaa;k=;sig=" + ("0" * 64),
                },
                body=b"{}",
            )
            self.assertEqual(st, 200)
            body = json.loads(raw.decode("utf-8"))
            self.assertEqual(body["principal"], f"host:{tester_id}")
            self.assertEqual(body["headers"].get("cookie"), "__Host-opendm=seat_tok_ok")
            self.assertNotIn(session_secret, json.dumps(body))

            # 3. Wire up a child key for broker DM + encounter runs
            child_key = "ck_" + secrets.token_urlsafe(24)
            gw.broker.tester_for_child_key = lambda k: tester_id if k == child_key else None
            st_dm, r_dm = broker_post("/broker/runs", child_key, {"kind": "dm", "game_id": "g_kill"})
            st_enc, r_enc = broker_post("/broker/runs", child_key, {"kind": "encounter"})
            self.assertEqual((st_dm, st_enc), (200, 200))

            # 4. killctl ai off -> broker 503 on DM runs (arena still 200) AND k=ai in X-Platform-Principal
            self.assertEqual(killctl_main(["--config", str(cfg_path), "ai", "off"]), 0)
            st_new_dm, out_new_dm = broker_post("/broker/runs", child_key, {"kind": "dm", "game_id": "g_kill_2"})
            self.assertEqual(st_new_dm, 503)
            self.assertEqual(out_new_dm, {"error": "AI DM paused."})
            st_dm_chat, _ = broker_post(
                "/broker/v1/chat/completions",
                r_dm["run_bearer"],
                {"messages": [{"role": "user", "content": "hi"}], "call_kind": "writer"},
            )
            self.assertEqual(st_dm_chat, 503)
            st_enc_chat, _ = broker_post(
                "/broker/v1/chat/completions",
                r_enc["run_bearer"],
                {"messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(st_enc_chat, 200)

            st_say, _, raw_say = pub_req("POST", "/v1/games/g_kill/seats/s1/say", body=b'{"text":"look"}')
            self.assertEqual(st_say, 200)
            self.assertEqual(json.loads(raw_say.decode("utf-8"))["kill_flags"], ["ai"])

            # 5. killctl say2 off -> k=ai,say2 in X-Platform-Principal; say route still forwards (tier 1 alive)
            self.assertEqual(killctl_main(["--config", str(cfg_path), "say2", "off"]), 0)
            st_say2, _, raw_say2 = pub_req("POST", "/v1/games/g_kill/seats/s1/say", body=b'{"text":"look"}')
            self.assertEqual(st_say2, 200)
            self.assertEqual(json.loads(raw_say2.decode("utf-8"))["kill_flags"], ["ai", "say2"])

            # 6. killctl all off -> 503 on BOTH OpenDM public routes and broker
            self.assertEqual(killctl_main(["--config", str(cfg_path), "all", "off"]), 0)
            st_pub_kill, _, _ = pub_req("GET", "/play/g_kill")
            self.assertEqual(st_pub_kill, 503)
            st_brk_kill, _ = broker_post(
                "/broker/v1/chat/completions",
                r_enc["run_bearer"],
                {"messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(st_brk_kill, 503)

            # Turn all switches back on -> everything resumes cleanly
            self.assertEqual(killctl_main(["--config", str(cfg_path), "all", "on"]), 0)
            self.assertEqual(killctl_main(["--config", str(cfg_path), "ai", "on"]), 0)
            self.assertEqual(killctl_main(["--config", str(cfg_path), "say2", "on"]), 0)
            st_resumed_pub, _, raw_resumed = pub_req("GET", "/play/g_kill")
            self.assertEqual(st_resumed_pub, 200)
            self.assertEqual(json.loads(raw_resumed.decode("utf-8"))["kill_flags"], [])
            st_resumed_dm, _ = broker_post(
                "/broker/v1/chat/completions",
                r_dm["run_bearer"],
                {"messages": [{"role": "user", "content": "hi"}], "call_kind": "writer"},
            )
            self.assertEqual(st_resumed_dm, 200)

            # 7. SSE streaming end-to-end through Gateway
            sse_out: dict[str, Any] = {"lines": []}

            def _read_sse() -> None:
                conn = http.client.HTTPConnection(pub_host, pub_port, timeout=10)
                try:
                    conn.request("GET", "/v1/games/g_kill/seats/s1/events", headers={"Accept": "text/event-stream"})
                    resp = conn.getresponse()
                    sse_out["status"] = resp.status
                    sse_out["ctype"] = resp.getheader("Content-Type")
                    sse_out["cc"] = resp.getheader("Cache-Control")
                    while True:
                        line = resp.readline()
                        if not line:
                            break
                        sse_out["lines"].append(line)
                finally:
                    conn.close()

            t_sse = threading.Thread(target=_read_sse, daemon=True)
            t_sse.start()
            # Wait for upstream SSE stream to enter, then release it
            deadline = 5.0
            while deadline > 0:
                with upstream._lock:
                    if upstream.sse_streams:
                        entered, release = upstream.sse_streams[-1]
                        break
                threading.Event().wait(0.02)
                deadline -= 0.02
            self.assertTrue(entered.wait(timeout=5.0))
            release.set()
            t_sse.join(timeout=5.0)
            self.assertFalse(t_sse.is_alive())
            self.assertEqual(sse_out["status"], 200)
            self.assertIn("text/event-stream", sse_out["ctype"])
            self.assertEqual(sse_out["cc"], "no-cache")
            joined = b"".join(sse_out["lines"])
            self.assertIn(b"event: ready", joined)
            self.assertIn(b"event: done", joined)
            assert gw.opendm_proxy is not None
            self.assertEqual(gw.opendm_proxy._sse_active, {})

            # 8. Oversized (> 64 KB) body rejected locally at Gateway with 413
            before = upstream.request_count
            st_413, _, raw_413 = pub_req(
                "POST", "/v1/games/g_kill/seats/s1/actions", body=b"x" * (OPENDM_MAX_BODY_BYTES + 1),
            )
            self.assertEqual(st_413, 413)
            self.assertEqual(json.loads(raw_413.decode("utf-8"))["error"]["code"], "payload_too_large")
            self.assertEqual(upstream.request_count, before)

            # 9. Zero secret leaks in audit log
            audit_text = (data_dir / "audit.jsonl").read_text(encoding="utf-8")
            for secret_str in (platform_secret.decode("utf-8"), api_key, session_secret):
                self.assertNotIn(secret_str, audit_text)

    def test_arena_gateway_without_opendm_does_not_expose_opendm_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp) / "arena")
            self.assertIsNone(cfg.opendm)
            gw = Gateway(cfg)
            gw.access_log = lambda line: None
            gw.start()
            self.addCleanup(gw.shutdown)
            self.assertIsNone(gw.opendm_proxy)

            pub_host, pub_port = gw.public_server.server_address[:2]
            conn = http.client.HTTPConnection(pub_host, pub_port, timeout=10)
            try:
                conn.request("GET", "/v1/games/g1/state")
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 401)
            finally:
                conn.close()

    def test_gateway_e2e_non_canonical_paths_hit_rate_limits(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tmp_path = Path(tmp.name)
        data_dir = tmp_path / "data"
        secret_file = tmp_path / "platform.secret"
        platform_secret = b"FAKE_GATEWAY_E2E_CANON_SECRET_123456"
        secret_file.write_bytes(platform_secret)
        os.chmod(secret_file, 0o600)

        wall_clock = _FakeClock(1_700_000_000.0)
        mono_clock = _FakeClock(5000.0)
        upstream = _FakeOpenDMServer(secret=platform_secret, clock=wall_clock)
        upstream_thread = threading.Thread(
            target=upstream.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        upstream_thread.start()
        self.addCleanup(upstream_thread.join, 5.0)
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)

        cfg = GatewayConfig(
            public_origin="https://opendm-canon.example",
            data_dir=data_dir,
            provider=ProviderConfig(
                base_url="https://api.example/v1",
                model="test-model",
                pricing=Pricing(input_per_mtok=1.0, output_per_mtok=2.0),
                auth="none",
            ),
            srd_web_cmd=("python3", "-m", "srd2024.web"),
            opendm=OpenDMConfig(
                upstream_url=upstream.url,
                platform_secret_file=secret_file,
            ),
        )
        gw = Gateway(cfg, clock=wall_clock, monotonic=mono_clock)
        gw.access_log = lambda line: None
        gw.start()
        self.addCleanup(gw.shutdown)

        pub_host, pub_port = gw.public_server.server_address[:2]

        def pub_post(target: str) -> int:
            conn = http.client.HTTPConnection(pub_host, pub_port, timeout=10)
            try:
                raw = b"{}"
                conn.request(
                    "POST",
                    target,
                    body=raw,
                    # A seat route is charged to its seat only with a credential (#335); the
                    # fake upstream accepts any, so every variant here carries the seat's cookie.
                    headers={"Content-Type": "application/json", "Content-Length": str(len(raw)),
                             "Cookie": "__Host-opendm=seat-token"},
                )
                resp = conn.getresponse()
                resp.read()
                return resp.status
            finally:
                conn.close()

        # Exhaust each route on its canonical path and confirm non-canonical variants return 429.
        # Advance monotonic clock by 120s between independent cases to refill the shared 120 RPM IP limiter.
        cases = [
            ("/v1/join", ["/v1/join/", "/v1/join%2F"], OPENDM_JOIN_IP_RPM),
            (
                "/v1/games/g1/seats/s1/say",
                [
                    "/v1/games/g1/seats/s1//say",
                    "/v1/games/g1/seats/s1/./say",
                    "/v1/games/g1/seats/s%31/say",
                ],
                OPENDM_SAY_RPM,
            ),
            ("/v1/games/g1/seats/s2/chat", ["/v1/games/g1/seats/s2/chat/"], OPENDM_CHAT_RPM),
            ("/v1/games/g1/seats/s3/actions", ["/v1/games/g1/seats/s3/actions/"], OPENDM_ACTION_RPM),
        ]
        for canonical, variants, cap in cases:
            mono_clock.advance(120.0)
            for i in range(cap):
                self.assertEqual(pub_post(canonical), 200, f"{canonical} request {i + 1}")
            for variant in variants:
                with self.subTest(canonical=canonical, variant=variant):
                    self.assertEqual(pub_post(variant), 429)

        # Ambiguous traversal / double-encoded slash paths return 400 at the proxy.
        mono_clock.advance(120.0)
        self.assertEqual(pub_post("/v1/games/g1/../../v1/join"), 400)
        self.assertEqual(pub_post("/v1/join%252f"), 400)

    def test_gateway_e2e_unauthenticated_rate_limit_isolation(self) -> None:
        """Regression: unauthenticated seat probes and multi-IP non-seat probes cannot starve other callers."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tmp_path = Path(tmp.name)
        data_dir = tmp_path / "gw"
        wall_clock = _FakeClock(1_750_000_000.0)
        mono_clock = _FakeClock(500.0)
        platform_secret = ("fake_plat_" + secrets.token_urlsafe(24)).encode("utf-8")

        secret_file = tmp_path / "platform.key"
        secret_file.write_bytes(platform_secret + b"\n")
        os.chmod(secret_file, 0o600)

        upstream = _FakeOpenDMServer(secret=platform_secret, clock=wall_clock)
        upstream.require_seat_cookie = "__Host-opendm=valid-seat-token"
        upstream.not_found_paths.add("/play/probe")
        upstream_thread = threading.Thread(
            target=upstream.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        )
        upstream_thread.start()
        self.addCleanup(upstream_thread.join, 5.0)
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)

        cfg = config_from_dict(
            {
                "public_origin": "https://opendm-test.example",
                "data_dir": str(data_dir),
                "client_ip_header": "X-Test-Client-IP",
                "opendm": {
                    "upstream_url": upstream.url,
                    "platform_secret_file": str(secret_file),
                },
                "srd_web_cmd": ["python3", "-m", "srd2024.web"],
                "provider": {
                    "base_url": "https://api.example/v1",
                    "model": "test-model",
                    "pricing": {"input_per_mtok": 1.0, "output_per_mtok": 2.0},
                    "auth": "none",
                },
            }
        )
        gw = Gateway(cfg, clock=wall_clock, monotonic=mono_clock)
        gw.access_log = lambda line: None
        gw.start()
        self.addCleanup(gw.shutdown)

        gw_host, gw_port = gw.public_server.server_address[:2]

        def send_req(
            method: str,
            target: str,
            *,
            client_ip: str,
            cookie: str | None = None,
            body: bytes = b"",
        ) -> tuple[int, bytes]:
            conn = http.client.HTTPConnection(gw_host, gw_port, timeout=10)
            try:
                hdrs: dict[str, str] = {"X-Test-Client-IP": client_ip, "Connection": "close"}
                if cookie is not None:
                    hdrs["Cookie"] = cookie
                if body:
                    hdrs["Content-Type"] = "application/json"
                    hdrs["Content-Length"] = str(len(body))
                conn.request(method, target, body=body or None, headers=hdrs)
                resp = conn.getresponse()
                return resp.status, resp.read()
            finally:
                conn.close()

        # Vector 1: 6 unauth POSTs from IP A must not cause 429 for authed IP B
        for _ in range(OPENDM_SAY_RPM):
            st, _ = send_req(
                "POST",
                "/v1/games/demo-game/seats/seat-1/say",
                client_ip="198.51.100.1",
                body=b'{"text":"probe"}',
            )
            self.assertEqual(st, 401)
        victim_say_status, _ = send_req(
            "POST",
            "/v1/games/demo-game/seats/seat-1/say",
            client_ip="198.51.100.2",
            cookie="__Host-opendm=valid-seat-token",
            body=b'{"text":"legitimate turn"}',
        )
        self.assertEqual(victim_say_status, 200)

        # Authenticated seat is still blocked on its 7th say request (5 more succeed, 7th -> 429)
        for _ in range(OPENDM_SAY_RPM - 1):
            st, _ = send_req(
                "POST",
                "/v1/games/demo-game/seats/seat-1/say",
                client_ip="198.51.100.2",
                cookie="__Host-opendm=valid-seat-token",
                body=b'{"text":"turn"}',
            )
            self.assertEqual(st, 200)
        st_7, _ = send_req(
            "POST",
            "/v1/games/demo-game/seats/seat-1/say",
            client_ip="198.51.100.2",
            cookie="__Host-opendm=valid-seat-token",
            body=b'{"text":"over limit"}',
        )
        self.assertEqual(st_7, 429)

        # Vector 2: 3 IPs x 90 GET /play/probe must not exhaust a shared bucket for a 4th/5th IP
        for ip in ("198.51.100.11", "198.51.100.12", "198.51.100.13"):
            for _ in range(90):
                st, _ = send_req("GET", "/play/probe", client_ip=ip)
                self.assertEqual(st, 404)
        victim_view_status, _ = send_req("GET", "/v/real-view", client_ip="198.51.100.20")
        victim_join_status, _ = send_req(
            "POST", "/v1/join", client_ip="198.51.100.21", body=b'{"code":"inert"}',
        )
        self.assertEqual(victim_view_status, 200)
        self.assertEqual(victim_join_status, 200)


if __name__ == "__main__":
    unittest.main()
