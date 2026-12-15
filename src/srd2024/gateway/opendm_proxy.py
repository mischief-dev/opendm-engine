"""OpenDM loopback reverse proxy and spec §9 rate limiters (C2 / S12).

Forwards OpenDM public routes (`/v1/*`, `/play/*`, `/j/*`, `/v/*`) exclusively to a
local `127.0.0.1:<port>` OpenDM server over HTTP, enforcing:
- strict loopback-only upstream address validation,
- strict request header allowlist (stripping any client-supplied `X-Platform-Principal`,
  `Forwarded`, `X-Forwarded-*`, `Proxy-*`, `X-OpenDM-*`),
- freshly HMAC-signed `X-Platform-Principal` carrying the verified principal and active
  `killctl` flags,
- OpenDM §9 per-IP, per-seat, and per-route token-bucket rate limits,
- 64 KB request body cap and <= 5 concurrent SSE streams per seat,
- metadata-only audit logging (`opendm_request` with route, method, status; never secrets
  or free text).
"""

from __future__ import annotations

import http.client
import json
import posixpath
import re
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import unquote

from .httputil import SESSION_COOKIE, RateLimiter
from .platform_header import PLATFORM_HEADER_NAME, sign_platform_header
from .store import AuditLog

# OpenDM spec §9 limits
OPENDM_MAX_BODY_BYTES = 64 * 1024
OPENDM_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
OPENDM_MAX_SSE_PER_SEAT = 5
# While proxying SSE, wake periodically so a dropped client can free its slot without waiting
# for the next upstream byte (or the full 120s connect timeout).
SSE_UPSTREAM_POLL_S = 5.0
OPENDM_IP_RPM = 120
OPENDM_JOIN_IP_RPM = 10
OPENDM_SEAT_RPM = 240
OPENDM_SAY_RPM = 6
OPENDM_CHAT_RPM = 20
OPENDM_ACTION_RPM = 60

# Strict allowlist of client headers forwarded to OpenDM upstream.
# Never forwards X-Platform-Principal, Forwarded, X-Forwarded-*, Proxy-*, or X-OpenDM-*.
OPENDM_FORWARD_REQUEST_HEADERS: tuple[str, ...] = (
    "Accept",
    "Accept-Language",
    "Content-Type",
    "Origin",
    "Sec-Fetch-Site",
    "Sec-Fetch-Mode",
    "Sec-Fetch-Dest",
    "If-None-Match",
    "If-Modified-Since",
    "Cache-Control",
    "Authorization",
    "Cookie",
    "X-SRD-CSRF",
    "Last-Event-ID",
)

_OPENDM_PREFIXES = ("/v1/", "/play/", "/j/", "/v/")
_LOOPBACK_UPSTREAM_RE = re.compile(r"\Ahttp://127\.0\.0\.1:([1-9][0-9]{0,4})\Z")
_BAD_PERCENT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_ENCODED_SLASH_RE = re.compile(r"%2[fF]")
_MAX_UNQUOTE_PASSES = 8
_SEAT_KEY_RE = re.compile(r"\A/v1/games/([A-Za-z0-9_-]{1,64})/seats/([A-Za-z0-9_-]{1,64})(?:/|\Z)")
# Case-insensitive on the last segment only; the rest of the path stays case-sensitive.
_SAY_RE = re.compile(r"\A/v1/games/[^/]+/seats/[^/]+/(?i:say)\Z")
_CHAT_RE = re.compile(r"\A/v1/games/[^/]+/seats/[^/]+/chat\Z")
_ACTION_RE = re.compile(r"\A/v1/games/[^/]+/seats/[^/]+/actions\Z")
_EVENTS_RE = re.compile(r"\A/v1/games/[^/]+/seats/[^/]+/events\Z")


def _normalize_opendm_path(path: str) -> str:
    """Canonicalize an OpenDM request path for prefix, route, and seat-key matching.

    Iteratively percent-decodes (rejecting malformed percent sequences, invalid UTF-8,
    excessive nesting, and control characters), collapses repeated slashes, resolves
    `.` and `..` segments via `posixpath.normpath`, collapses any leading `//`, and
    strips trailing slashes except for `"/"`.
    """
    if not isinstance(path, str):
        raise ValueError("Path must be a string.")
    cur = path
    for _ in range(_MAX_UNQUOTE_PASSES):
        if _BAD_PERCENT_RE.search(cur):
            raise ValueError("Malformed percent-encoding in path.")
        decoded = unquote(cur, errors="strict")
        if decoded == cur:
            break
        cur = decoded
    else:
        raise ValueError("Excessive percent-encoding nesting in path.")

    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in cur):
        raise ValueError("Control characters are not allowed in path.")

    collapsed = re.sub(r"/+", "/", cur)
    if not collapsed.startswith("/"):
        collapsed = "/" + collapsed
    norm = posixpath.normpath(collapsed)
    # posixpath.normpath preserves a leading "//" on POSIX; collapse explicitly.
    if norm.startswith("//"):
        norm = "/" + norm.lstrip("/")
    if norm != "/":
        norm = norm.rstrip("/")
    return norm


def _is_ambiguous_opendm_path(path: str) -> bool:
    """Return True if `path` has invalid encodings, `..` segments, or double-encoded slashes."""
    if not isinstance(path, str):
        return True
    cur = path
    if ".." in cur.split("/"):
        return True
    for pass_idx in range(_MAX_UNQUOTE_PASSES):
        if _BAD_PERCENT_RE.search(cur):
            return True
        try:
            decoded = unquote(cur, errors="strict")
        except UnicodeDecodeError:
            return True
        if decoded == cur:
            break
        if ".." in decoded.split("/"):
            return True
        # After the first decode pass, a remaining %2f/%2F indicates double-encoded slashes.
        if pass_idx >= 0 and _ENCODED_SLASH_RE.search(decoded):
            return True
        cur = decoded
    else:
        return True

    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in cur):
        return True
    return False


def parse_loopback_upstream(url: str) -> tuple[str, int]:
    """Validate and parse an OpenDM upstream URL.

    Strictly accepts `http://127.0.0.1:<port>` with port in 1..65535 and no path,
    query, fragment, or credentials. Raises ValueError for anything else.
    """
    if not isinstance(url, str):
        raise ValueError("OpenDM upstream URL must be a string.")
    match = _LOOPBACK_UPSTREAM_RE.match(url)
    if match is None:
        raise ValueError("OpenDM upstream URL must be strictly http://127.0.0.1:<port> with no path, query, fragment, or credentials.")
    port = int(match.group(1))
    if not (1 <= port <= 65535):
        raise ValueError("OpenDM upstream port must be between 1 and 65535.")
    return "127.0.0.1", port


def is_opendm_path(path: str) -> bool:
    """Return True when `path` belongs to the OpenDM public route space."""
    if not isinstance(path, str):
        return False
    try:
        norm = _normalize_opendm_path(path)
    except ValueError:
        return path.startswith(_OPENDM_PREFIXES)
    return norm.startswith(_OPENDM_PREFIXES)


def extract_seat_key(path: str) -> str | None:
    """Extract canonical `seat:<game_id>:<seat_id>` rate-limit key from a seat route."""
    if not isinstance(path, str):
        return None
    try:
        norm = _normalize_opendm_path(path)
    except ValueError:
        return None
    match = _SEAT_KEY_RE.match(norm)
    if match is None:
        return None
    return f"seat:{match.group(1)}:{match.group(2)}"


def classify_opendm_route(method: str, path: str, accept: str = "") -> str:
    """Classify an OpenDM HTTP request into a coarse route bucket for rate limiting & audit."""
    method_u = method.upper()
    try:
        norm = _normalize_opendm_path(path)
    except ValueError:
        return "api"
    if norm.startswith("/j/") or (method_u == "POST" and norm == "/v1/join"):
        return "join"
    if norm.startswith("/v/"):
        return "view"
    if norm.startswith("/play/"):
        return "board"
    if method_u == "POST" and _SAY_RE.match(norm):
        return "say"
    if method_u == "POST" and _CHAT_RE.match(norm):
        return "chat"
    if method_u == "POST" and _ACTION_RE.match(norm):
        return "action"
    if method_u == "GET" and (_EVENTS_RE.match(norm) or "text/event-stream" in accept.lower()):
        return "sse"
    return "api"


def _get_header_ci(incoming_headers: Any, name: str) -> str | None:
    """Case-insensitive header lookup for HTTPMessage, mappings, or (k, v) iterables."""
    if incoming_headers is None:
        return None
    target = name.lower()
    sep = "; " if target == "cookie" else ", "
    get_all = getattr(incoming_headers, "get_all", None)
    if callable(get_all):
        values = get_all(name)
        if not values:
            return None
        cleaned = [str(v) for v in values if v is not None]
        return sep.join(cleaned) if cleaned else None
    if isinstance(incoming_headers, Mapping):
        found: list[str] = []
        for k, v in incoming_headers.items():
            if isinstance(k, str) and k.lower() == target and v is not None:
                if isinstance(v, (list, tuple)):
                    found.extend(str(item) for item in v if item is not None)
                else:
                    found.append(str(v))
        return sep.join(found) if found else None
    found_pairs: list[str] = []
    for k, v in incoming_headers:
        if isinstance(k, str) and k.lower() == target and v is not None:
            found_pairs.append(str(v))
    return sep.join(found_pairs) if found_pairs else None


def _strip_gateway_session_cookie(cookie_header: str) -> str | None:
    """Drop the gateway's own session cookie before forwarding cookies to OpenDM."""
    kept: list[str] = []
    for part in cookie_header.split(";"):
        item = part.strip()
        if not item:
            continue
        name = item.partition("=")[0].strip()
        if name == SESSION_COOKIE:
            continue
        kept.append(item)
    return "; ".join(kept) if kept else None


def _has_upstream_credential(incoming_headers: Any) -> bool:
    """Return True when the request carries a forwarded credential header for OpenDM."""
    auth = _get_header_ci(incoming_headers, "Authorization")
    if auth and auth.strip():
        return True
    cookie = _get_header_ci(incoming_headers, "Cookie")
    if cookie and _strip_gateway_session_cookie(cookie) is not None:
        return True
    return False


def _is_event_stream_content_type(ctype: str) -> bool:
    """Return True when a Content-Type header's media type is text/event-stream."""
    return ctype.split(";", 1)[0].strip().lower() == "text/event-stream"


def _rate_limited_reply(retry_after_s: int) -> tuple[int, dict[str, Any], dict[str, str]]:
    return (
        429,
        {
            "ok": False,
            "error": {
                "code": "rate_limited",
                "message": "Too many requests.",
                "retry_after_s": retry_after_s,
            },
        },
        {"Retry-After": str(retry_after_s)},
    )


class OpenDMProxy:
    """Loopback reverse proxy and §9 rate-limit enforcer for OpenDM."""

    def __init__(
        self,
        *,
        upstream_url: str,
        platform_secret: bytes,
        kill_switches: Any,
        audit: AuditLog,
        public_host: str,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.upstream_host, self.upstream_port = parse_loopback_upstream(upstream_url)
        if not isinstance(platform_secret, (bytes, bytearray)) or len(platform_secret) < 16:
            raise ValueError("platform_secret must be at least 16 bytes.")
        self._platform_secret = bytes(platform_secret)
        self.kill_switches = kill_switches
        self.audit = audit
        self.public_host = public_host
        self.clock = clock
        self.monotonic = monotonic

        self.ip_rate = RateLimiter(OPENDM_IP_RPM / 60.0, OPENDM_IP_RPM, clock=monotonic)
        self.join_ip_rate = RateLimiter(OPENDM_JOIN_IP_RPM / 60.0, OPENDM_JOIN_IP_RPM, clock=monotonic)
        self.seat_rate = RateLimiter(OPENDM_SEAT_RPM / 60.0, OPENDM_SEAT_RPM, clock=monotonic)
        self.say_rate = RateLimiter(OPENDM_SAY_RPM / 60.0, OPENDM_SAY_RPM, clock=monotonic)
        self.chat_rate = RateLimiter(OPENDM_CHAT_RPM / 60.0, OPENDM_CHAT_RPM, clock=monotonic)
        self.action_rate = RateLimiter(OPENDM_ACTION_RPM / 60.0, OPENDM_ACTION_RPM, clock=monotonic)

        self._sse_lock = threading.Lock()
        self._sse_active: dict[str, int] = {}

    def check_limits(
        self,
        *,
        method: str,
        path: str,
        client_ip: str,
        principal_key: str | None,
        accept: str = "",
        defer_principal_charge: bool = False,
        peek_principal: bool = True,
    ) -> tuple[int, dict[str, Any], dict[str, str]] | None:
        """Apply §9 per-IP, per-seat, and per-route token-bucket limits."""
        route = classify_opendm_route(method, path, accept)
        if not self.ip_rate.allow(client_ip):
            return _rate_limited_reply(5)
        if route == "join" and not self.join_ip_rate.allow(client_ip):
            return _rate_limited_reply(60)
        if not principal_key or principal_key == "platform":
            return None
        if defer_principal_charge:
            if not peek_principal:
                return None
            if not self.seat_rate.peek(principal_key):
                return _rate_limited_reply(5)
            if route == "say" and not self.say_rate.peek(principal_key):
                return _rate_limited_reply(10)
            if route == "chat" and not self.chat_rate.peek(principal_key):
                return _rate_limited_reply(5)
            if route == "action" and not self.action_rate.peek(principal_key):
                return _rate_limited_reply(2)
            return None
        if not self.seat_rate.allow(principal_key):
            return _rate_limited_reply(5)
        if route == "say" and not self.say_rate.allow(principal_key):
            return _rate_limited_reply(10)
        if route == "chat" and not self.chat_rate.allow(principal_key):
            return _rate_limited_reply(5)
        if route == "action" and not self.action_rate.allow(principal_key):
            return _rate_limited_reply(2)
        return None

    def charge_principal_limits(
        self,
        *,
        route: str,
        principal_key: str,
    ) -> tuple[int, dict[str, Any], dict[str, str]] | None:
        """Debit per-seat and per-route token buckets after upstream confirms authentication."""
        if not principal_key or principal_key == "platform":
            return None
        if not self.seat_rate.allow(principal_key):
            return _rate_limited_reply(5)
        if route == "say" and not self.say_rate.allow(principal_key):
            return _rate_limited_reply(10)
        if route == "chat" and not self.chat_rate.allow(principal_key):
            return _rate_limited_reply(5)
        if route == "action" and not self.action_rate.allow(principal_key):
            return _rate_limited_reply(2)
        return None

    def acquire_sse(self, seat_key: str) -> bool:
        """Reserve one concurrent SSE stream slot for `seat_key` (max OPENDM_MAX_SSE_PER_SEAT)."""
        with self._sse_lock:
            current = self._sse_active.get(seat_key, 0)
            if current >= OPENDM_MAX_SSE_PER_SEAT:
                return False
            self._sse_active[seat_key] = current + 1
            return True

    def release_sse(self, seat_key: str) -> None:
        """Release one concurrent SSE stream slot for `seat_key`."""
        with self._sse_lock:
            current = self._sse_active.get(seat_key, 0)
            if current <= 1:
                self._sse_active.pop(seat_key, None)
            else:
                self._sse_active[seat_key] = current - 1

    def build_upstream_headers(
        self,
        *,
        method: str,
        target: str,
        incoming_headers: Any,
        principal: str,
        body_len: int,
    ) -> dict[str, str]:
        """Build strictly allowlisted upstream headers plus freshly signed X-Platform-Principal."""
        headers: dict[str, str] = {}
        for name in OPENDM_FORWARD_REQUEST_HEADERS:
            val = _get_header_ci(incoming_headers, name)
            if val is None:
                continue
            if name.lower() == "cookie":
                val = _strip_gateway_session_cookie(val)
                if val is None:
                    continue
            headers[name] = val
        headers["Host"] = self.public_host
        if body_len > 0:
            headers["Content-Length"] = str(body_len)
        kill_flags = self.kill_switches.active_flags() if self.kill_switches is not None else ()
        headers[PLATFORM_HEADER_NAME] = sign_platform_header(
            secret=self._platform_secret,
            method=method,
            target=target,
            principal=principal,
            kill_flags=kill_flags,
            clock=self.clock,
        )
        return headers

    def forward_request(
        self,
        *,
        method: str,
        path: str,
        target: str,
        incoming_headers: Any,
        body: bytes,
        client_ip: str,
        principal: str,
        write_response: Callable[[int, list[tuple[str, str]], bytes], None],
        stream_sse: Callable[[int, list[tuple[str, str]], Any], None] | None = None,
    ) -> int:
        """Enforce §9 limits, sign the platform header, and proxy one request to OpenDM."""
        method_u = method.upper()
        accept = _get_header_ci(incoming_headers, "Accept") or ""
        route = classify_opendm_route(method_u, path, accept)

        def _write_json(status_code: int, payload: dict[str, Any], extra: dict[str, str] | None = None) -> int:
            raw = json.dumps(payload).encode("utf-8")
            hdrs: list[tuple[str, str]] = [("Content-Type", "application/json; charset=utf-8")]
            if extra:
                hdrs.extend(extra.items())
            write_response(status_code, hdrs, raw)
            return status_code

        if _is_ambiguous_opendm_path(path):
            status = _write_json(
                400,
                {"ok": False, "error": {"code": "bad_request", "message": "Invalid request path."}},
            )
            self.audit.write("opendm_request", route=route, method=method_u, status=status)
            return status

        if len(body) > OPENDM_MAX_BODY_BYTES:
            status = _write_json(
                413,
                {"ok": False, "error": {"code": "payload_too_large", "message": "Request body too large."}},
            )
            self.audit.write("opendm_request", route=route, method=method_u, status=status)
            return status

        path_seat_key = extract_seat_key(path)
        limit_principal_key = path_seat_key or (None if principal == "platform" else principal)
        defer_principal_charge = path_seat_key is not None
        peek_principal = (
            principal != "platform" or _has_upstream_credential(incoming_headers)
            if defer_principal_charge
            else False
        )
        # Keep non-seat unauthenticated SSE streams isolated per IP instead of a global "platform" key.
        seat_key = path_seat_key or (f"ip:{client_ip}" if principal == "platform" else principal)
        limited = self.check_limits(
            method=method_u,
            path=path,
            client_ip=client_ip,
            principal_key=limit_principal_key,
            accept=accept,
            defer_principal_charge=defer_principal_charge,
            peek_principal=peek_principal,
        )
        if limited is not None:
            status, payload, extra = limited
            _write_json(status, payload, extra)
            self.audit.write("opendm_request", route=route, method=method_u, status=status)
            return status

        acquired_sse = False
        status = 502
        conn: http.client.HTTPConnection | None = None
        try:
            headers = self.build_upstream_headers(
                method=method_u,
                target=target,
                incoming_headers=incoming_headers,
                principal=principal,
                body_len=len(body),
            )
            try:
                conn = http.client.HTTPConnection(self.upstream_host, self.upstream_port, timeout=120)
                conn.request(method_u, target, body=body if body else None, headers=headers)
                resp = conn.getresponse()
            except (OSError, http.client.HTTPException):
                status = _write_json(
                    502,
                    {"ok": False, "error": {"code": "unavailable", "message": "Upstream unavailable."}},
                )
                return status

            resp_status = int(resp.status)
            resp_headers = list(resp.getheaders())
            if (
                defer_principal_charge
                and limit_principal_key is not None
                and resp_status not in (401, 403, 404)
            ):
                post_limited = self.charge_principal_limits(
                    route=route,
                    principal_key=limit_principal_key,
                )
                if post_limited is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass
                    conn = None
                    l_status, l_payload, l_extra = post_limited
                    status = _write_json(l_status, l_payload, l_extra)
                    return status
            is_event_stream = any(
                _is_event_stream_content_type(v)
                for k, v in resp_headers
                if k.lower() == "content-type"
            )
            if is_event_stream:
                if not self.acquire_sse(seat_key):
                    try:
                        conn.close()
                    except OSError:
                        pass
                    conn = None
                    status = _write_json(
                        429,
                        {
                            "ok": False,
                            "error": {
                                "code": "rate_limited",
                                "message": "Too many concurrent event streams.",
                                "retry_after_s": 5,
                            },
                        },
                        {"Retry-After": "5"},
                    )
                    return status
                acquired_sse = True
                if stream_sse is not None:
                    # stream_sse must poll via select (not sock timeout) so idle streams stay alive (#277 MF1).
                    status = resp_status
                    stream_sse(resp_status, resp_headers, resp)
                    return status

            try:
                data = resp.read(OPENDM_MAX_RESPONSE_BYTES + 1)
            except (OSError, http.client.HTTPException):
                status = _write_json(
                    502,
                    {"ok": False, "error": {"code": "unavailable", "message": "Upstream unavailable."}},
                )
                return status

            if len(data) > OPENDM_MAX_RESPONSE_BYTES:
                status = _write_json(
                    502,
                    {"ok": False, "error": {"code": "unavailable", "message": "Upstream response too large."}},
                )
                return status

            status = resp_status
            write_response(resp_status, resp_headers, data)
            return status
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
            if acquired_sse:
                self.release_sse(seat_key)
            self.audit.write("opendm_request", route=route, method=method_u, status=status)
