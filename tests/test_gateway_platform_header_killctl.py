"""Tests for X-Platform-Principal HMAC header signing/verification and killctl (OpenDM C2 / S12)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from srd2024.gateway.config import GatewayConfig, Pricing, ProviderConfig, config_from_dict
from srd2024.gateway.killctl import KILL_SCOPES, KillSwitches, main as killctl_main
from srd2024.gateway.platform_header import (
    ALLOWED_KILL_FLAGS,
    MAX_CLOCK_SKEW_S,
    NONCE_RE,
    PLATFORM_HEADER_NAME,
    PRINCIPAL_RE,
    PROTOCOL_VERSION,
    REPLAY_WINDOW_S,
    PlatformHeaderError,
    ReplayCache,
    VerifiedPrincipal,
    canonical_string,
    read_platform_secret,
    sign_platform_header,
    verify_platform_header,
)
from srd2024.gateway.store import AuditLog

REPO_ROOT = Path(__file__).resolve().parent.parent


def _ephemeral_secret(label: str = "primary") -> bytes:
    """Deterministic non-secret test bytes (>= 16 bytes) derived only for unit tests."""
    return hashlib.sha256(f"opendm-test-fixture-{label}".encode("utf-8")).hexdigest()[:32].encode("ascii")


def _make_config(data_dir: Path, *, kill_file: Path | None = None) -> GatewayConfig:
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
    )


def _write_config_json(path: Path, data_dir: Path, *, kill_file: Path | None = None) -> None:
    payload: dict[str, object] = {
        "public_origin": "https://playtest.example.test",
        "data_dir": str(data_dir),
        "provider": {
            "base_url": "http://127.0.0.1:9999/v1",
            "model": "test-model",
            "auth": "none",
            "pricing": {"input_per_mtok": 1.0, "output_per_mtok": 2.0},
        },
        "srd_web_cmd": ["python3", "bin/srd-web"],
    }
    if kill_file is not None:
        payload["kill_file"] = str(kill_file)
    # Sanity-check schema against config_from_dict so fixture stays valid.
    config_from_dict(payload, base_dir=path.parent)
    path.write_text(json.dumps(payload), encoding="utf-8")


class TestPlatformHeader(unittest.TestCase):
    def test_constants(self) -> None:
        self.assertEqual(PLATFORM_HEADER_NAME, "X-Platform-Principal")
        self.assertEqual(PROTOCOL_VERSION, "v1")
        self.assertEqual(MAX_CLOCK_SKEW_S, 60)
        self.assertEqual(REPLAY_WINDOW_S, 120)
        self.assertEqual(ALLOWED_KILL_FLAGS, frozenset({"ai", "say2"}))
        self.assertIsNotNone(PRINCIPAL_RE.fullmatch("platform"))
        self.assertIsNotNone(PRINCIPAL_RE.fullmatch(f"seat:{'g' * 64}:{'s' * 64}"))
        self.assertIsNone(PRINCIPAL_RE.fullmatch(f"seat:{'g' * 65}:{'s' * 65}"))
        self.assertIsNotNone(NONCE_RE.fullmatch("A" * 16))

    def test_round_trip_empty_and_non_empty_kill_flags(self) -> None:
        secret = _ephemeral_secret("rt")
        now = 1_750_000_000
        clock = lambda: float(now)

        cases: list[tuple[str, str, str, tuple[str, ...], frozenset[str]]] = [
            ("GET", "/health", "platform", (), frozenset()),
            ("post", "/api/v1/turn?id=12", "host:user_01-a:9", ("ai",), frozenset({"ai"})),
            ("POST", "/dm/say", "seat:seat-42", ("say2",), frozenset({"say2"})),
            ("DELETE", "/session/9", "dm:dm_99", ("say2", "ai", "ai"), frozenset({"ai", "say2"})),
        ]
        cache = ReplayCache()
        for method, target, principal, flags_in, expected_flags in cases:
            with self.subTest(method=method, principal=principal, flags_in=flags_in):
                hdr = sign_platform_header(
                    secret=secret,
                    method=method,
                    target=target,
                    principal=principal,
                    kill_flags=flags_in,
                    clock=clock,
                )
                verified = verify_platform_header(
                    hdr,
                    secret=secret,
                    method=method.upper(),
                    target=target,
                    clock=clock,
                    replay_cache=cache,
                )
                self.assertIsInstance(verified, VerifiedPrincipal)
                self.assertEqual(verified.principal, principal)
                self.assertEqual(verified.ts, now)
                self.assertTrue(NONCE_RE.fullmatch(verified.nonce))
                self.assertEqual(verified.kill_flags, expected_flags)
                # Ensure wire format carries sorted unique k=...
                expected_k = ",".join(sorted(expected_flags))
                self.assertIn(f";k={expected_k};sig=", hdr)

    def test_canonical_string_layout(self) -> None:
        s = canonical_string(
            method="POST",
            target="/v1/turn",
            principal="dm:alpha",
            ts=1700000000,
            nonce="abcdefghijklmnop",
            kill_flags=("ai", "say2"),
        )
        self.assertEqual(s, "v1\nPOST\n/v1/turn\ndm:alpha\n1700000000\nabcdefghijklmnop\nai,say2")

    def test_tampered_fields_and_wrong_secret_rejected(self) -> None:
        secret = _ephemeral_secret("tamper-a")
        wrong_secret = _ephemeral_secret("tamper-b")
        now = 1_750_000_500
        clock = lambda: float(now)
        nonce = "NonCe_0123456789abcdef"

        hdr = sign_platform_header(
            secret=secret,
            method="POST",
            target="/api/turn",
            principal="host:alice",
            kill_flags=("ai",),
            ts=now,
            nonce=nonce,
            clock=clock,
        )
        parts = hdr.split(";")
        sig_val = parts[5].split("=", 1)[1]
        flipped_sig = ("0" if sig_val[0] != "0" else "1") + sig_val[1:]

        # Tampered call-site binding: method, target, wrong secret
        with self.assertRaises(PlatformHeaderError) as cm:
            verify_platform_header(hdr, secret=secret, method="GET", target="/api/turn", clock=clock)
        self.assertNotIn(secret.decode(), str(cm.exception))
        self.assertNotIn(sig_val, str(cm.exception))

        with self.assertRaises(PlatformHeaderError):
            verify_platform_header(hdr, secret=secret, method="POST", target="/api/turn2", clock=clock)

        with self.assertRaises(PlatformHeaderError) as cm2:
            verify_platform_header(hdr, secret=wrong_secret, method="POST", target="/api/turn", clock=clock)
        self.assertNotIn(wrong_secret.decode(), str(cm2.exception))
        self.assertNotIn(sig_val, str(cm2.exception))

        # Tampered header fields
        tampered_headers = [
            ";".join(["v2", *parts[1:]]),
            ";".join([parts[0], "p=host:mallory", *parts[2:]]),
            ";".join([parts[0], parts[1], f"ts={now + 1}", *parts[3:]]),
            ";".join([parts[0], parts[1], parts[2], "n=DifferentNonce123456", *parts[4:]]),
            ";".join([parts[0], parts[1], parts[2], parts[3], "k=", parts[5]]),
            ";".join([parts[0], parts[1], parts[2], parts[3], "k=ai,say2", parts[5]]),
            ";".join([parts[0], parts[1], parts[2], parts[3], "k=say2,ai", parts[5]]),
            ";".join([parts[0], parts[1], parts[2], parts[3], "k=ai,ai", parts[5]]),
            ";".join([parts[0], parts[1], parts[2], parts[3], "k=all", parts[5]]),
            ";".join([*parts[:5], f"sig={flipped_sig}"]),
            ";".join([*parts[:5], f"sig={sig_val.upper()}"]),
            ";".join([parts[0], parts[2], parts[1], parts[3], parts[4], parts[5]]),  # swapped order
            hdr + ";extra=1",
            ";".join(parts[:5]),  # missing sig
            ";".join([parts[0], f"ts=+{now}", *parts[2:]]),
            ";".join([parts[0], parts[1], f"ts= {now}", *parts[3:]]),
        ]
        for bad in tampered_headers:
            with self.subTest(bad=bad):
                with self.assertRaises(PlatformHeaderError) as exc_ctx:
                    verify_platform_header(bad, secret=secret, method="POST", target="/api/turn", clock=clock)
                self.assertNotIn(secret.decode(), str(exc_ctx.exception))
                self.assertNotIn(sig_val, str(exc_ctx.exception))

    def test_clock_skew_boundaries(self) -> None:
        secret = _ephemeral_secret("skew")
        now = 1_750_001_000
        clock = lambda: float(now)

        cache = ReplayCache()
        for delta in (-MAX_CLOCK_SKEW_S, 0, MAX_CLOCK_SKEW_S):
            hdr = sign_platform_header(
                secret=secret,
                method="GET",
                target="/ok",
                principal="platform",
                ts=now + delta,
            )
            verified = verify_platform_header(
                hdr, secret=secret, method="GET", target="/ok", clock=clock, replay_cache=cache,
            )
            self.assertEqual(verified.ts, now + delta)

        for delta in (-(MAX_CLOCK_SKEW_S + 1), MAX_CLOCK_SKEW_S + 1):
            hdr = sign_platform_header(
                secret=secret,
                method="GET",
                target="/expired",
                principal="platform",
                ts=now + delta,
            )
            with self.assertRaises(PlatformHeaderError):
                verify_platform_header(hdr, secret=secret, method="GET", target="/expired", clock=clock)

    def test_replay_protection_forged_isolation_and_expiry(self) -> None:
        secret = _ephemeral_secret("replay")
        current_time = [1_750_002_000]
        clock = lambda: float(current_time[0])
        cache = ReplayCache(window_s=REPLAY_WINDOW_S, max_entries=100)

        nonce = "FixedNonce_0123456789"
        real_hdr = sign_platform_header(
            secret=secret,
            method="POST",
            target="/turn",
            principal="seat:p1",
            ts=current_time[0],
            nonce=nonce,
        )
        # Forged header reusing the same nonce must fail signature check BEFORE touching replay cache.
        forged_hdr = sign_platform_header(
            secret=_ephemeral_secret("attacker"),
            method="POST",
            target="/turn",
            principal="seat:p1",
            ts=current_time[0],
            nonce=nonce,
        )
        with self.assertRaises(PlatformHeaderError):
            verify_platform_header(
                forged_hdr,
                secret=secret,
                method="POST",
                target="/turn",
                clock=clock,
                replay_cache=cache,
            )

        # Authentic header with the same nonce still succeeds because the forged attempt did not pollute cache.
        verified = verify_platform_header(
            real_hdr,
            secret=secret,
            method="POST",
            target="/turn",
            clock=clock,
            replay_cache=cache,
        )
        self.assertEqual(verified.nonce, nonce)

        # Immediate replay is rejected.
        with self.assertRaises(PlatformHeaderError):
            verify_platform_header(
                real_hdr,
                secret=secret,
                method="POST",
                target="/turn",
                clock=clock,
                replay_cache=cache,
            )

        # At exact window boundary (now - seen_ts == REPLAY_WINDOW_S), nonce is still cached.
        current_time[0] += REPLAY_WINDOW_S
        self.assertFalse(cache.check_and_record(nonce, current_time[0]))

        # After window expires (now - seen_ts == REPLAY_WINDOW_S + 1), nonce is evicted and accepted again.
        current_time[0] += 1
        fresh_same_nonce = sign_platform_header(
            secret=secret,
            method="POST",
            target="/turn",
            principal="seat:p1",
            ts=current_time[0],
            nonce=nonce,
        )
        verified_again = verify_platform_header(
            fresh_same_nonce,
            secret=secret,
            method="POST",
            target="/turn",
            clock=clock,
            replay_cache=cache,
        )
        self.assertEqual(verified_again.nonce, nonce)

    def test_replay_cache_bounded_and_thread_safe(self) -> None:
        cache = ReplayCache(window_s=120, max_entries=5)
        for i in range(5):
            self.assertTrue(cache.check_and_record(f"nonce_item_{i:06d}", 1000 + i))
        for i in range(5, 20):
            self.assertFalse(cache.check_and_record(f"nonce_item_{i:06d}", 1000 + i))
        self.assertEqual(set(cache._entries), {f"nonce_item_{i:06d}" for i in range(5)})
        # Still inside the window: the first nonce is a replay, and it was not evicted to make room.
        self.assertFalse(cache.check_and_record("nonce_item_000000", 1100))
        self.assertIn("nonce_item_000000", cache._entries)

        # Concurrent check_and_record for the same nonce: exactly one thread wins.
        shared_cache = ReplayCache(window_s=120, max_entries=1000)
        results: list[bool] = []
        lock = threading.Lock()
        barrier = threading.Barrier(16)

        def worker() -> None:
            barrier.wait()
            ok = shared_cache.check_and_record("shared_nonce_12345678", 2000)
            with lock:
                results.append(ok)

        threads = [threading.Thread(target=worker) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 15)


    def test_verify_distinguishes_replay_cache_full(self) -> None:
        secret = _ephemeral_secret("full")
        cache = ReplayCache(window_s=120, max_entries=1)
        current_time = [1_000]
        clock = lambda: current_time[0]
        first = sign_platform_header(
            secret=secret,
            method="GET",
            target="/ok",
            principal="seat:p1",
            ts=current_time[0],
            nonce="nonce_full_slot_01",
        )
        verify_platform_header(first, secret=secret, method="GET", target="/ok", clock=clock, replay_cache=cache)
        second = sign_platform_header(
            secret=secret,
            method="GET",
            target="/ok",
            principal="seat:p1",
            ts=current_time[0],
            nonce="nonce_full_slot_02",
        )
        with self.assertRaises(PlatformHeaderError) as ctx:
            verify_platform_header(second, secret=secret, method="GET", target="/ok", clock=clock, replay_cache=cache)
        self.assertIn("replay cache full", str(ctx.exception).lower())
        # Actual replay still uses the replay wording.
        with self.assertRaises(PlatformHeaderError) as replay_ctx:
            verify_platform_header(first, secret=secret, method="GET", target="/ok", clock=clock, replay_cache=cache)
        self.assertIn("replay detected", str(replay_ctx.exception).lower())
        self.assertNotIn("cache full", str(replay_ctx.exception).lower())

    def test_replay_cache_full_accepts_again_after_expiry(self) -> None:
        cache = ReplayCache(window_s=120, max_entries=1)
        self.assertTrue(cache.check_and_record("nonce_a", 1000))
        self.assertFalse(cache.check_and_record("nonce_b", 1000))
        self.assertFalse(cache.check_and_record("nonce_a", 1120))
        self.assertTrue(cache.check_and_record("nonce_b", 1121))

    def test_verify_requires_replay_cache(self) -> None:
        secret = _ephemeral_secret("cache-required")
        now = 1_750_006_000
        clock = lambda: float(now)
        hdr = sign_platform_header(
            secret=secret,
            method="POST",
            target="/v1/turn",
            principal="platform",
            ts=now,
            clock=clock,
        )
        with self.assertRaises(PlatformHeaderError) as cm:
            verify_platform_header(
                hdr,
                secret=secret,
                method="POST",
                target="/v1/turn",
                clock=clock,
                replay_cache=None,
            )
        self.assertEqual(str(cm.exception), "Replay cache is required.")
        verified = verify_platform_header(
            hdr,
            secret=secret,
            method="POST",
            target="/v1/turn",
            clock=clock,
            replay_cache=ReplayCache(),
        )
        self.assertIsInstance(verified, VerifiedPrincipal)
        self.assertEqual(verified.principal, "platform")

    def test_sign_input_validation(self) -> None:
        secret = _ephemeral_secret("val")
        with self.assertRaises(PlatformHeaderError):
            sign_platform_header(secret=b"short", method="GET", target="/", principal="platform")
        with self.assertRaises(PlatformHeaderError):
            sign_platform_header(secret="not-bytes-1234567890", method="GET", target="/", principal="platform")  # type: ignore[arg-type]
        with self.assertRaises(PlatformHeaderError):
            sign_platform_header(secret=secret, method="G1", target="/", principal="platform")
        with self.assertRaises(PlatformHeaderError):
            sign_platform_header(secret=secret, method="GET", target="no-leading-slash", principal="platform")
        with self.assertRaises(PlatformHeaderError):
            sign_platform_header(secret=secret, method="GET", target="/bad\r\npath", principal="platform")
        with self.assertRaises(PlatformHeaderError):
            sign_platform_header(secret=secret, method="GET", target="/bad\x00path", principal="platform")
        with self.assertRaises(PlatformHeaderError):
            sign_platform_header(secret=secret, method="GET", target="/" + "a" * 2048, principal="platform")
        with self.assertRaises(PlatformHeaderError):
            sign_platform_header(secret=secret, method="GET", target="/", principal="admin:root")
        with self.assertRaises(PlatformHeaderError):
            sign_platform_header(secret=secret, method="GET", target="/", principal="platform", kill_flags=("bogus",))
        with self.assertRaises(PlatformHeaderError):
            sign_platform_header(secret=secret, method="GET", target="/", principal="platform", kill_flags="ai")
        with self.assertRaises(PlatformHeaderError):
            sign_platform_header(secret=secret, method="GET", target="/", principal="platform", ts=True)
        with self.assertRaises(PlatformHeaderError):
            sign_platform_header(secret=secret, method="GET", target="/", principal="platform", ts=-5)
        with self.assertRaises(PlatformHeaderError):
            sign_platform_header(secret=secret, method="GET", target="/", principal="platform", nonce="short")

    def test_deterministic_fuzz_hostile_headers(self) -> None:
        secret = _ephemeral_secret("fuzz")
        secret_text = secret.decode("ascii")
        now = 1_750_005_000
        clock = lambda: float(now)
        valid_hdr = sign_platform_header(
            secret=secret,
            method="POST",
            target="/v1/action",
            principal="dm:fuzz_1",
            kill_flags=("ai",),
            ts=now,
            nonce="FuzzValidNonce_123456",
        )
        valid_sig = valid_hdr.rsplit("sig=", 1)[1]

        rng = random.Random(20261201)
        hostile: list[object] = [
            "",
            " ",
            None,
            12345,
            b"v1;p=platform",
            valid_hdr + "\n",
            valid_hdr + "\r\nX-Injected: 1",
            valid_hdr.replace("p=", "p=\x00"),
            "v1;p=platform;ts=١٧٥٠٠٠٥٠٠٠;n=AAAAAAAAAAAAAAAA;k=;sig=" + "0" * 64,  # Arabic-Indic digits
            "v1;p=host:\u202eabc;ts=" + str(now) + ";n=AAAAAAAAAAAAAAAA;k=;sig=" + "0" * 64,  # bidi RLO
            "v1;p=platform;ts=" + str(now) + ";n=AAAAAAAAAAAAAAAA;k=;sig=" + "a" * 64 + "x" * 600,  # oversized
            "v1;p=platform;ts=" + str(now) + ";n=AAAAAAAAAAAAAAAA;k=;sig=" + "a" * 63,
            "v1;p=platform;ts=" + str(now) + ";n=AAAAAAAAAAAAAAAA;k=;sig=" + "a" * 65,
            "v1;p=platform;ts=-1;n=AAAAAAAAAAAAAAAA;k=;sig=" + "a" * 64,
            "v1;p=platform;ts=0;n=AAAAAAAAAAAAAAAA;k=;sig=" + "a" * 64,
            "v1;p=platform;p=platform;ts=1;n=AAAAAAAAAAAAAAAA;k=;sig=" + "a" * 64,
            ";" * 20,
            "=" * 50,
            "v1;" * 100,
        ]
        # Truncations of a valid header
        for cut in range(1, len(valid_hdr)):
            if cut % 3 == 0:
                hostile.append(valid_hdr[:cut])

        alphabet = "abcdefghijklmnopqrstuvwxyz0123456789;:=,-_ \t\r\n\x00\u202e\u200b\uff10"
        for _ in range(250):
            mode = rng.randrange(5)
            if mode == 0:
                length = rng.randint(0, 600)
                hostile.append("".join(rng.choice(alphabet) for _ in range(length)))
            elif mode == 1:
                # Random byte/char mutation of valid header
                idx = rng.randrange(len(valid_hdr))
                ch = rng.choice(alphabet)
                if ch == valid_hdr[idx]:
                    ch = "Z" if ch != "Z" else "Y"
                hostile.append(valid_hdr[:idx] + ch + valid_hdr[idx + 1 :])
            elif mode == 2:
                # Shuffled segments
                segs = valid_hdr.split(";")
                rng.shuffle(segs)
                if segs != valid_hdr.split(";"):
                    hostile.append(";".join(segs))
            elif mode == 3:
                # Duplicate or drop a segment
                segs = valid_hdr.split(";")
                segs.append(rng.choice(segs))
                hostile.append(";".join(segs))
            else:
                # Near-valid fields with bad sig or bad principal/flags
                p_val = rng.choice(["platform", "host:a", "bad:x", "host:a\u202e"])
                ts_val = rng.choice([str(now), "+" + str(now), str(now - 999), "nan"])
                n_val = "".join(rng.choice("abcd_-; ") for _ in range(rng.randint(5, 70)))
                k_val = rng.choice(["", "ai", "say2,ai", "ai,ai", "all", "ai,"])
                sig_val = "".join(rng.choice("0123456789abcdefgZ") for _ in range(rng.choice([0, 32, 64, 65])))
                hostile.append(f"v1;p={p_val};ts={ts_val};n={n_val};k={k_val};sig={sig_val}")

        self.assertGreaterEqual(len(hostile), 250)
        for sample in hostile:
            with self.assertRaises(PlatformHeaderError) as cm:
                verify_platform_header(
                    sample,  # type: ignore[arg-type]
                    secret=secret,
                    method="POST",
                    target="/v1/action",
                    clock=clock,
                )
            msg = str(cm.exception)
            self.assertNotIn(secret_text, msg)
            self.assertNotIn(valid_sig, msg)

    def test_read_platform_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            good_file = p / "platform.key"
            expected = _ephemeral_secret("file")
            good_file.write_text(f"  {expected.decode('ascii')}\n", encoding="utf-8")
            self.assertEqual(read_platform_secret(good_file), expected)

            short_file = p / "short.key"
            short_file.write_text("123456789012345\n", encoding="utf-8")  # 15 bytes
            with self.assertRaises(PlatformHeaderError):
                read_platform_secret(short_file)

            empty_file = p / "empty.key"
            empty_file.write_text("   \n\t ", encoding="utf-8")
            with self.assertRaises(PlatformHeaderError):
                read_platform_secret(empty_file)

            bad_utf8 = p / "bad.key"
            bad_utf8.write_bytes(b"\xff\xfe" * 16)
            with self.assertRaises(PlatformHeaderError):
                read_platform_secret(bad_utf8)

            with self.assertRaises(PlatformHeaderError):
                read_platform_secret(p / "missing.key")


class TestKillSwitchesAndCli(unittest.TestCase):
    def test_kill_switches_state_and_audit(self) -> None:
        self.assertEqual(KILL_SCOPES, ("ai", "say2", "all"))
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "gw_data"
            cfg = _make_config(data_dir)
            switches = KillSwitches(cfg)
            audit = AuditLog(data_dir / "audit.jsonl", clock=lambda: 1_750_010_000.0)

            self.assertEqual(switches.all_file, cfg.effective_kill_file)
            self.assertEqual(switches.ai_file, data_dir / "KILL_AI")
            self.assertEqual(switches.say2_file, data_dir / "KILL_SAY2")
            self.assertEqual(switches.status(), {"all_off": False, "ai_off": False, "say2_off": False})
            self.assertEqual(switches.active_flags(), ())

            st = switches.set_switch("ai", "off", audit=audit)
            self.assertEqual(st, {"all_off": False, "ai_off": True, "say2_off": False})
            self.assertTrue(switches.ai_file.exists())
            self.assertEqual(switches.active_flags(), ("ai",))

            st = switches.set_switch("say2", "off", audit=audit)
            self.assertEqual(st, {"all_off": False, "ai_off": True, "say2_off": True})
            self.assertTrue(switches.say2_file.exists())
            self.assertEqual(switches.active_flags(), ("ai", "say2"))

            st = switches.set_switch("all", "off", audit=audit)
            self.assertEqual(st, {"all_off": True, "ai_off": True, "say2_off": True})
            self.assertTrue(cfg.effective_kill_file.exists())
            # active_flags only includes non-all flags
            self.assertEqual(switches.active_flags(), ("ai", "say2"))

            st = switches.set_switch("ai", "on", audit=audit)
            self.assertEqual(st, {"all_off": True, "ai_off": False, "say2_off": True})
            self.assertFalse(switches.ai_file.exists())
            self.assertEqual(switches.active_flags(), ("say2",))

            st = switches.set_switch("say2", "on", audit=audit)
            st = switches.set_switch("all", "on", audit=audit)
            self.assertEqual(st, {"all_off": False, "ai_off": False, "say2_off": False})
            self.assertFalse(cfg.effective_kill_file.exists())
            self.assertEqual(switches.active_flags(), ())

            with self.assertRaises(ValueError):
                switches.set_switch("unknown", "off")
            with self.assertRaises(ValueError):
                switches.set_switch("ai", "toggle")

            events = [
                json.loads(line)
                for line in (data_dir / "audit.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(
                [(e["event"], e["scope"], e["state"]) for e in events],
                [
                    ("killctl", "ai", "off"),
                    ("killctl", "say2", "off"),
                    ("killctl", "all", "off"),
                    ("killctl", "ai", "on"),
                    ("killctl", "say2", "on"),
                    ("killctl", "all", "on"),
                ],
            )

    def test_custom_effective_kill_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            custom_kill = root / "custom" / "GLOBAL_KILL"
            cfg = _make_config(root / "data", kill_file=custom_kill)
            switches = KillSwitches(cfg)

            self.assertEqual(switches.all_file, custom_kill)
            switches.set_switch("all", "off")
            self.assertTrue(custom_kill.exists())
            self.assertTrue(switches.is_all_off())
            switches.set_switch("all", "on")
            self.assertFalse(custom_kill.exists())

    def test_killctl_cli_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            cfg_path = root / "gateway.json"
            _write_config_json(cfg_path, data_dir)

            def run_cli(*args: str) -> dict[str, bool]:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = killctl_main(["--config", str(cfg_path), *args])
                self.assertEqual(rc, 0)
                return json.loads(buf.getvalue())

            data_dir.mkdir(parents=True, exist_ok=True)
            data_dir.chmod(0o755)
            self.assertEqual(run_cli("status"), {"all_off": False, "ai_off": False, "say2_off": False})
            self.assertEqual(data_dir.stat().st_mode & 0o777, 0o700)

            data_dir.chmod(0o755)
            self.assertEqual(run_cli("ai", "off"), {"all_off": False, "ai_off": True, "say2_off": False})
            self.assertEqual(data_dir.stat().st_mode & 0o777, 0o700)
            self.assertTrue((data_dir / "KILL_AI").exists())

            self.assertEqual(run_cli("say2", "off"), {"all_off": False, "ai_off": True, "say2_off": True})
            self.assertTrue((data_dir / "KILL_SAY2").exists())

            self.assertEqual(run_cli("all", "off"), {"all_off": True, "ai_off": True, "say2_off": True})
            self.assertTrue((data_dir / "KILL").exists())

            self.assertEqual(run_cli("status"), {"all_off": True, "ai_off": True, "say2_off": True})

            self.assertEqual(run_cli("ai", "on"), {"all_off": True, "ai_off": False, "say2_off": True})
            self.assertEqual(run_cli("say2", "on"), {"all_off": True, "ai_off": False, "say2_off": False})
            self.assertEqual(run_cli("all", "on"), {"all_off": False, "ai_off": False, "say2_off": False})

            audit_lines = [
                json.loads(line)
                for line in (data_dir / "audit.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(audit_lines), 6)
            self.assertTrue(all(ev["event"] == "killctl" for ev in audit_lines))

    def test_bin_killctl_executable(self) -> None:
        bin_path = REPO_ROOT / "bin" / "killctl"
        self.assertTrue(bin_path.is_file())
        self.assertTrue(os.access(bin_path, os.X_OK))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            cfg_path = root / "gateway.json"
            _write_config_json(cfg_path, data_dir)

            proc = subprocess.run(
                [str(bin_path), "--config", str(cfg_path), "ai", "off"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout), {"all_off": False, "ai_off": True, "say2_off": False})
            self.assertTrue((data_dir / "KILL_AI").exists())

            proc2 = subprocess.run(
                [sys.executable, str(bin_path), "--config", str(cfg_path), "status"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertEqual(json.loads(proc2.stdout), {"all_off": False, "ai_off": True, "say2_off": False})


if __name__ == "__main__":
    unittest.main()
