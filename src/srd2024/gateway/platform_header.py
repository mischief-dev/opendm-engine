"""HMAC-SHA256 signing and verification for the X-Platform-Principal header (OpenDM spec §2, F7).

Wire format:
    v1;p=<principal>;ts=<unix_seconds>;n=<nonce>;k=<comma_sorted_kill_flags>;sig=<hex_hmac_sha256>

Canonical signing string:
    v1\n<METHOD>\n<target>\n<principal>\n<ts>\n<nonce>\n<comma_sorted_kill_flags>

Fail-closed by construction: any malformed header, invalid field, out-of-skew timestamp,
bad signature, or replayed nonce raises PlatformHeaderError without leaking the secret or
expected MAC.
"""

from __future__ import annotations

import hashlib
import heapq
import hmac
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

PLATFORM_HEADER_NAME = "X-Platform-Principal"
PROTOCOL_VERSION = "v1"
MAX_CLOCK_SKEW_S = 60
REPLAY_WINDOW_S = 120
ALLOWED_KILL_FLAGS = frozenset({"ai", "say2"})

PRINCIPAL_RE = re.compile(r"^(?:platform|(?:host|seat|dm):[A-Za-z0-9_:-]{1,129})$")
NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_METHOD_RE = re.compile(r"^[A-Z]{3,10}$")
_TS_RE = re.compile(r"^[0-9]{1,20}$")

_MIN_SECRET_BYTES = 16
_MAX_HEADER_LEN = 512
_MAX_TARGET_LEN = 2048
_FIELD_KEYS = ("p", "ts", "n", "k", "sig")


class PlatformHeaderError(ValueError):
    """Raised when signing inputs or an incoming X-Platform-Principal header fail validation."""


@dataclass(frozen=True)
class VerifiedPrincipal:
    principal: str
    ts: int
    nonce: str
    kill_flags: frozenset[str]


class ReplayCache:
    """Thread-safe, bounded replay window for verified platform header nonces."""

    def __init__(self, *, window_s: int = REPLAY_WINDOW_S, max_entries: int = 100_000) -> None:
        if isinstance(window_s, bool) or not isinstance(window_s, int) or window_s < 0:
            raise ValueError("window_s must be a non-negative integer.")
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise ValueError("max_entries must be a positive integer.")
        self.window_s = window_s
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: dict[str, int] = {}
        self._heap: list[tuple[int, str]] = []

    def check_and_record(self, nonce: str, now: int) -> bool:
        """Return True and record nonce if unseen in the active window; False on replay or when full.

        A full cache rejects the new nonce. Dropping one that is still inside the window would let a
        caller replay it. Use `reject_reason` after a False return to distinguish full vs replay.
        """
        return self.admit(nonce, now) == "ok"

    def admit(self, nonce: str, now: int) -> str:
        """Return 'ok' and record, or 'replay' / 'full' without recording."""
        with self._lock:
            self._evict_expired_locked(now)
            if nonce in self._entries:
                return "replay"
            if len(self._entries) >= self.max_entries:
                return "full"
            self._entries[nonce] = now
            heapq.heappush(self._heap, (now, nonce))
            return "ok"

    def _evict_expired_locked(self, now: int) -> None:
        while self._heap and (now - self._heap[0][0]) > self.window_s:
            seen_ts, old_nonce = heapq.heappop(self._heap)
            if self._entries.get(old_nonce) == seen_ts:
                del self._entries[old_nonce]


def canonical_string(
    *,
    method: str,
    target: str,
    principal: str,
    ts: int,
    nonce: str,
    kill_flags: tuple[str, ...],
) -> str:
    """Build the canonical newline-delimited payload covered by the HMAC-SHA256 signature."""
    return f"{PROTOCOL_VERSION}\n{method}\n{target}\n{principal}\n{ts}\n{nonce}\n{','.join(kill_flags)}"


def _validate_secret(secret: bytes) -> bytes:
    if not isinstance(secret, (bytes, bytearray)) or len(secret) < _MIN_SECRET_BYTES:
        raise PlatformHeaderError("Platform secret must be at least 16 bytes.")
    return bytes(secret)


def _validate_method(method: str) -> str:
    if not isinstance(method, str):
        raise PlatformHeaderError("Invalid HTTP method.")
    normalized = method.upper()
    if not _METHOD_RE.fullmatch(normalized):
        raise PlatformHeaderError("Invalid HTTP method.")
    return normalized


def _validate_target(target: str) -> str:
    if (
        not isinstance(target, str)
        or not target.startswith("/")
        or len(target) > _MAX_TARGET_LEN
        or "\r" in target
        or "\n" in target
        or "\x00" in target
    ):
        raise PlatformHeaderError("Invalid request target.")
    return target


def _normalize_kill_flags(kill_flags: Iterable[str]) -> tuple[str, ...]:
    if isinstance(kill_flags, (str, bytes, bytearray)):
        raise PlatformHeaderError("kill_flags must be an iterable of flag names.")
    seen: set[str] = set()
    for flag in kill_flags:
        if not isinstance(flag, str) or flag not in ALLOWED_KILL_FLAGS:
            raise PlatformHeaderError("Unknown kill flag.")
        seen.add(flag)
    return tuple(sorted(seen))


def sign_platform_header(
    *,
    secret: bytes,
    method: str,
    target: str,
    principal: str,
    kill_flags: Iterable[str] = (),
    ts: int | None = None,
    nonce: str | None = None,
    clock: Callable[[], float] = time.time,
) -> str:
    """Sign an X-Platform-Principal header value for a single HTTP request."""
    key = _validate_secret(secret)
    normalized_method = _validate_method(method)
    validated_target = _validate_target(target)
    if not isinstance(principal, str) or not PRINCIPAL_RE.fullmatch(principal):
        raise PlatformHeaderError("Invalid platform principal.")
    flags = _normalize_kill_flags(kill_flags)

    if ts is None:
        ts_int = int(clock())
    else:
        if isinstance(ts, bool) or not isinstance(ts, int):
            raise PlatformHeaderError("Platform header timestamp must be an integer.")
        ts_int = ts
    if ts_int < 0:
        raise PlatformHeaderError("Platform header timestamp must be non-negative.")

    if nonce is None:
        nonce_val = secrets.token_urlsafe(16)
    else:
        if not isinstance(nonce, str) or not NONCE_RE.fullmatch(nonce):
            raise PlatformHeaderError("Invalid platform header nonce.")
        nonce_val = nonce

    canonical = canonical_string(
        method=normalized_method,
        target=validated_target,
        principal=principal,
        ts=ts_int,
        nonce=nonce_val,
        kill_flags=flags,
    )
    sig = hmac.new(key, canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{PROTOCOL_VERSION};p={principal};ts={ts_int};n={nonce_val};k={','.join(flags)};sig={sig}"


def verify_platform_header(
    header_value: str,
    *,
    secret: bytes,
    method: str,
    target: str,
    clock: Callable[[], float] = time.time,
    max_skew_s: int = MAX_CLOCK_SKEW_S,
    replay_cache: ReplayCache | None = None,
) -> VerifiedPrincipal:
    """Verify an X-Platform-Principal header value; raise PlatformHeaderError on any failure."""
    key = _validate_secret(secret)
    normalized_method = _validate_method(method)
    validated_target = _validate_target(target)
    if isinstance(max_skew_s, bool) or not isinstance(max_skew_s, int) or max_skew_s < 0:
        raise PlatformHeaderError("Invalid clock skew bound.")

    if (
        not isinstance(header_value, str)
        or not (1 <= len(header_value) <= _MAX_HEADER_LEN)
        or "\r" in header_value
        or "\n" in header_value
        or "\x00" in header_value
    ):
        raise PlatformHeaderError("Invalid platform header.")

    parts = header_value.split(";")
    if len(parts) != 6:
        raise PlatformHeaderError("Malformed platform header.")
    if parts[0] != PROTOCOL_VERSION:
        raise PlatformHeaderError("Unsupported platform header version.")

    fields: dict[str, str] = {}
    for part, expected_key in zip(parts[1:], _FIELD_KEYS):
        if "=" not in part:
            raise PlatformHeaderError("Malformed platform header field.")
        field_key, field_val = part.split("=", 1)
        if field_key != expected_key:
            raise PlatformHeaderError("Unexpected platform header field order or name.")
        fields[field_key] = field_val

    principal = fields["p"]
    if not PRINCIPAL_RE.fullmatch(principal):
        raise PlatformHeaderError("Invalid platform principal.")

    ts_raw = fields["ts"]
    if not _TS_RE.fullmatch(ts_raw):
        raise PlatformHeaderError("Invalid platform header timestamp.")
    ts_int = int(ts_raw)

    nonce = fields["n"]
    if not NONCE_RE.fullmatch(nonce):
        raise PlatformHeaderError("Invalid platform header nonce.")

    k_raw = fields["k"]
    if k_raw == "":
        flags: tuple[str, ...] = ()
    else:
        raw_flags = k_raw.split(",")
        if any(flag not in ALLOWED_KILL_FLAGS for flag in raw_flags):
            raise PlatformHeaderError("Unknown kill flag in platform header.")
        sorted_unique = tuple(sorted(set(raw_flags)))
        if tuple(raw_flags) != sorted_unique:
            raise PlatformHeaderError("Platform header kill flags must be sorted and unique.")
        flags = sorted_unique

    sig = fields["sig"]
    if not _HEX64_RE.fullmatch(sig):
        raise PlatformHeaderError("Invalid platform header signature format.")

    now = int(clock())
    if abs(now - ts_int) > max_skew_s:
        raise PlatformHeaderError("Platform header timestamp out of skew window.")

    canonical = canonical_string(
        method=normalized_method,
        target=validated_target,
        principal=principal,
        ts=ts_int,
        nonce=nonce,
        kill_flags=flags,
    )
    expected = hmac.new(key, canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise PlatformHeaderError("Invalid platform header signature.")

    # After signature and skew, so a bad header still fails for its own reason when no cache is passed.
    if replay_cache is None:
        raise PlatformHeaderError("Replay cache is required.")
    admitted = replay_cache.admit(nonce, now)
    if admitted == "full":
        raise PlatformHeaderError("Platform header replay cache full.")
    if admitted != "ok":
        raise PlatformHeaderError("Platform header replay detected.")

    return VerifiedPrincipal(
        principal=principal,
        ts=ts_int,
        nonce=nonce,
        kill_flags=frozenset(flags),
    )


def read_platform_secret(path: str | Path) -> bytes:
    """Read and validate the shared HMAC secret from a file (stripped UTF-8, >= 16 bytes)."""
    try:
        raw = Path(path).read_text(encoding="utf-8").strip().encode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PlatformHeaderError("Unable to read platform secret.") from exc
    if len(raw) < _MIN_SECRET_BYTES:
        raise PlatformHeaderError("Platform secret must be at least 16 bytes.")
    return raw
