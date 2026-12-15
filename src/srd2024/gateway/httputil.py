"""Strict request-parsing helpers for the gateway (#182). Everything here is fuzzed (tests/test_gateway_fuzz.py).

The gateway is the only internet-facing code, so parsing is deliberately narrow: anything unexpected is refused,
never "repaired".
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

SESSION_COOKIE = "__Host-srdpt"  # __Host- prefix: browsers require Secure, Path=/ and no Domain
# Fail-safe cap on all Cookie headers together. Generous on purpose: under Sprites url-auth the browser also sends the
# Sprites login cookie, and other cookies on the origin are none of our business (#213).
MAX_COOKIE_HEADER = 16 * 1024
_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_CONTENT_LENGTH_RE = re.compile(r"\A[0-9]{1,12}\Z")
INVITE_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{22}$")  # token_urlsafe(16)
RUN_ID_RE = re.compile(r"^r_[A-Za-z0-9_-]{22}$")
GAME_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
DM_CALL_KINDS = frozenset({"writer", "judge", "rewrite", "ending", "ending_judge", "parse"})


class BadRequest(Exception):
    def __init__(self, status: int, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra


def session_secret_from_cookie_header(header: str | list[str] | None) -> str | None:
    """The session secret, or None.

    Only `__Host-srdpt` is read. Every other cookie, well-formed or not, is skipped: under Sprites url-auth the
    browser also sends the Sprites login cookie, and a foreign cookie must never cost a tester their session (#213).
    `header` may be several Cookie header values (some proxies split them); they are joined with "; ".

    Refuses (None) when the headers together exceed MAX_COOKIE_HEADER, when the session cookie appears more than
    once, or when its value isn't a url-safe secret. Never logs or echoes a value.
    """
    if not header:
        return None
    if isinstance(header, list):
        header = "; ".join(header)
    if len(header) > MAX_COOKIE_HEADER:
        return None
    found: list[str] = []
    for part in header.split(";"):
        name, sep, value = part.strip().partition("=")
        if not sep or name != SESSION_COOKIE:
            continue  # foreign, empty or malformed: not ours, skip it
        value = value.strip()
        if value.startswith('"') and value.endswith('"') and len(value) >= 2:
            value = value[1:-1]
        found.append(value)
    if len(found) != 1 or not _SECRET_RE.match(found[0]):
        return None
    return found[0]


def session_cookie(secret: str, max_age_s: int) -> str:
    return f"{SESSION_COOKIE}={secret}; Max-Age={int(max_age_s)}; Path=/; Secure; HttpOnly; SameSite=Strict"


def clear_session_cookie() -> str:
    return f"{SESSION_COOKIE}=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Strict"


def bearer(header: str | None) -> str | None:
    if not header or len(header) > 512:
        return None
    scheme, _, value = header.partition(" ")
    value = value.strip()
    if scheme.lower() != "bearer" or not _SECRET_RE.match(value):
        return None
    return value


def json_depth_ok(value: Any, max_depth: int, max_nodes: int = 200_000) -> bool:
    """Iterative depth/size check (no recursion, so hostile nesting can't blow the stack)."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    nodes = 0
    while stack:
        v, d = stack.pop()
        nodes += 1
        if d > max_depth or nodes > max_nodes:
            return False
        if isinstance(v, dict):
            stack.extend((x, d + 1) for x in v.values())
        elif isinstance(v, list):
            stack.extend((x, d + 1) for x in v)
    return True


def parse_json_body(raw: bytes, *, max_depth: int = 32) -> Any:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BadRequest(400, "Body must be UTF-8 JSON.") from exc
    try:
        value = json.loads(text, parse_constant=_no_constants)
    except (ValueError, RecursionError) as exc:
        raise BadRequest(400, "Body must be valid JSON.") from exc
    if not json_depth_ok(value, max_depth):
        raise BadRequest(400, "JSON is nested too deeply.")
    return value


def _no_constants(name: str) -> Any:
    raise ValueError(f"{name} is not allowed")


def _header_values(headers: Any, name: str) -> list[str]:
    """Return every header value for `name` (case-insensitive) across HTTPMessage, mappings, or pairs."""
    if headers is None:
        return []
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        values = get_all(name)
        return [str(v) for v in values if v is not None] if values else []
    target = name.lower()
    if isinstance(headers, Mapping):
        found: list[str] = []
        for k, v in headers.items():
            if isinstance(k, str) and k.lower() == target and v is not None:
                if isinstance(v, (list, tuple)):
                    found.extend(str(item) for item in v if item is not None)
                else:
                    found.append(str(v))
        return found
    return [str(v) for k, v in headers if isinstance(k, str) and k.lower() == target and v is not None]


def content_length(headers: Any, max_body: int | None) -> int:
    """Parse and validate Content-Length framing (RFC 9112 §6.3, #263).

    Refuses Transfer-Encoding (411), Transfer-Encoding combined with Content-Length (400),
    malformed tokens (400), and differing Content-Length values across duplicate headers or
    comma-separated lists (400). Identical valid values collapse to that single length. When
    `max_body` is provided, rejects lengths > `max_body` with 413.
    """
    te_values = _header_values(headers, "Transfer-Encoding")
    raw_values = _header_values(headers, "Content-Length")
    if te_values and raw_values:
        # Both framings together is a request-smuggling shape: 400, not 411.
        raise BadRequest(400, "Transfer-Encoding and Content-Length conflict.")
    if te_values:
        raise BadRequest(411, "Chunked bodies are not accepted; send Content-Length.")
    if not raw_values:
        return 0
    tokens: list[str] = []
    for raw in raw_values:
        for part in raw.split(","):
            token = part.strip(" \t")
            if not _CONTENT_LENGTH_RE.match(token):
                raise BadRequest(400, "Bad Content-Length.")
            tokens.append(token)
    if len(set(tokens)) != 1:
        raise BadRequest(400, "Conflicting Content-Length.")
    n = int(tokens[0])
    if max_body is not None and n > max_body:
        raise BadRequest(413, "Request body too large.")
    return n


class RateLimiter:
    """Token bucket per key. Deterministic under an injected clock."""

    def __init__(self, rate_per_s: float, burst: int, clock: Callable[[], float] = time.monotonic,
                 max_keys: int = 10_000) -> None:
        self.rate = float(rate_per_s)
        self.burst = float(burst)
        self.clock = clock
        self.max_keys = max_keys
        self._b: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, cost: float = 1.0) -> bool:
        now = self.clock()
        with self._lock:
            tokens, last = self._b.get(key, (self.burst, now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            ok = tokens >= cost
            if ok:
                tokens -= cost
            if key not in self._b and len(self._b) >= self.max_keys:
                # Drop one key. clear() would refill every bucket and loosen the limit.
                oldest_key = min(self._b, key=lambda k: (self._b[k][1], k))
                del self._b[oldest_key]
            self._b[key] = (tokens, now)
            return ok

    def refund(self, key: str, cost: float = 1.0) -> None:
        """Give back `cost` tokens `allow` took from `key` (capped at the burst). A key that has
        been dropped since is not recreated: a fresh bucket is already full."""
        now = self.clock()
        with self._lock:
            entry = self._b.get(key)
            if entry is None:
                return
            tokens, last = entry
            tokens = min(self.burst, tokens + (now - last) * self.rate + cost)
            self._b[key] = (tokens, now)
