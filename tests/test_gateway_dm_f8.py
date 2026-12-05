"""OpenDM C2 (Freeze F8): broker & gateway tests for kind='dm', multi-game runs, temperature, JSON mode, AI Studio
auth, call_kind audit, mid-game caps, ai_killed hook, agentic example config, and SQLite migration.

Stdlib unittest only; ephemeral fake keys generated at runtime via secrets.token_urlsafe; no real keys, no network.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import random
import secrets
import sqlite3
import string
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from srd2024.gateway.broker import Broker
from srd2024.gateway.config import Caps, ConfigError, config_from_dict, load_config
from srd2024.gateway.httputil import DM_CALL_KINDS, GAME_ID_RE
from srd2024.gateway.server import Gateway
from srd2024.gateway.store import AuditLog, Store, sha256_hex
from tests.helpers import REPO_ROOT
from tests.test_gateway import FAKE_CHILD, ORIGIN, Clock


class FakeGeminiTransport:
    """Native Gemini generateContent fake that records every upstream request."""

    def __init__(self, *, status: int = 200, meta: dict[str, int] | None = None,
                 reply_text: str = '{"narration": "A torch flickers."}',
                 error_body: bytes | None = None) -> None:
        self.calls: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        self.status = status
        self.meta = meta if meta is not None else {
            "promptTokenCount": 500,
            "candidatesTokenCount": 100,
            "thoughtsTokenCount": 0,
            "cachedContentTokenCount": 0,
            "totalTokenCount": 600,
        }
        self.reply_text = reply_text
        self.error_body = error_body

    def __call__(self, url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
        self.calls.append((url, dict(headers), json.loads(body)))
        if self.status != 200:
            return self.status, (self.error_body if self.error_body is not None else b'{"error": "upstream failed"}')
        out = {
            "candidates": [{"content": {"role": "model", "parts": [{"text": self.reply_text}]},
                            "finishReason": "STOP"}],
            "usageMetadata": self.meta,
        }
        return 200, json.dumps(out).encode("utf-8")


class FakeOpenAITransport:
    """OpenAI-compatible chat/completions fake that records every upstream request."""

    def __init__(self, *, status: int = 200, usage: dict[str, int] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        self.status = status
        self.usage = usage or {"prompt_tokens": 500, "completion_tokens": 100, "total_tokens": 600}

    def __call__(self, url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
        self.calls.append((url, dict(headers), json.loads(body)))
        if self.status != 200:
            return self.status, b'{"error": "upstream failed"}'
        out = {
            "id": "chatcmpl_fake",
            "choices": [{"message": {"role": "assistant", "content": '{"ok": true}'}, "finish_reason": "stop"}],
            "usage": self.usage,
        }
        return 200, json.dumps(out).encode("utf-8")


def make_dm_config(
    data_dir: Path,
    *,
    api: str = "gemini",
    auth: str = "bearer",
    api_key_file: Path | None = None,
    extra_body: dict[str, Any] | None = None,
    caps: dict[str, float] | None = None,
    limits: dict[str, Any] | None = None,
    thinking_level: str = "none",
    max_tokens: int = 1024,
    dm_enabled: bool = True,
) -> Any:
    provider: dict[str, Any] = {
        "base_url": "https://generativelanguage.googleapis.com" if api == "gemini" else "https://provider.example.test/v1",
        "model": "gemini-4-neon",
        "api": api,
        "auth": auth,
        "max_tokens": max_tokens,
        "thinking_level": thinking_level,
        "pricing": {"input_per_mtok": 3.0, "output_per_mtok": 15.0, "cached_input_per_mtok": 0.15},
    }
    if auth == "bearer":
        if api_key_file is not None:
            provider["api_key_file"] = str(api_key_file)
        else:
            provider["api_key_env"] = "GATEWAY_DM_F8_TEST_KEY_UNUSED"
    if extra_body is not None:
        provider["extra_body"] = dict(extra_body)
    raw: dict[str, Any] = {
        "public_origin": ORIGIN,
        "data_dir": str(data_dir),
        "dm_enabled": dm_enabled,
        "srd_web_cmd": [sys.executable, str(FAKE_CHILD)],
        "provider": provider,
        "caps": caps or {"per_run_usd": 2.00, "per_tester_day_usd": 4.00, "global_day_usd": 6.00},
        "limits": {
            "child_start_timeout_s": 10,
            "child_term_grace_s": 3,
            "tester_burst": 1000,
            "tester_rps": 1000,
            **(limits or {}),
        },
    }
    return config_from_dict(raw)


def read_audit(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def chat_body(**extra: Any) -> dict[str, Any]:
    return {"messages": [{"role": "user", "content": "Describe the tavern."}], **extra}


class _BrokerHarness(unittest.TestCase):
    """Lightweight unit harness around Broker + Store + AuditLog with no child processes."""

    def make_broker(
        self,
        *,
        api: str = "gemini",
        auth: str = "bearer",
        api_key_file: Path | None = None,
        extra_body: dict[str, Any] | None = None,
        caps: dict[str, float] | None = None,
        limits: dict[str, Any] | None = None,
        thinking_level: str = "none",
        max_tokens: int = 1024,
        dm_enabled: bool = True,
        transport: Any = None,
        api_key: str | None = None,
        killed: Any = None,
        ai_killed: Any = None,
        trace_reader: Any = None,
        question_for: Any = None,
    ) -> tuple[Broker, Store, Path, dict[str, str], Any]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data_dir = Path(tmp.name) / "gw"
        clock = Clock()
        cfg = make_dm_config(
            data_dir,
            api=api,
            auth=auth,
            api_key_file=api_key_file,
            extra_body=extra_body,
            caps=caps,
            limits=limits,
            thinking_level=thinking_level,
            max_tokens=max_tokens,
            dm_enabled=dm_enabled,
        )
        store = Store(data_dir / "gateway.sqlite3", clock=clock)
        self.addCleanup(store.close)
        audit_path = data_dir / "audit.jsonl"
        audit = AuditLog(audit_path, clock=clock)
        child_keys: dict[str, str] = {}
        tx = transport if transport is not None else (FakeGeminiTransport() if api == "gemini" else FakeOpenAITransport())
        effective_key = api_key
        if auth == "bearer" and api_key_file is None and effective_key is None:
            effective_key = "ephemeral_" + secrets.token_urlsafe(24)
        broker = Broker(
            cfg,
            store,
            audit,
            tester_for_child_key=lambda k: child_keys.get(k),
            killed=killed or (lambda: False),
            ai_killed=ai_killed,
            self_url=lambda: "http://127.0.0.1:19999/broker",
            transport=tx,
            api_key=effective_key,
            trace_reader=trace_reader,
            question_for=question_for,
        )
        return broker, store, audit_path, child_keys, tx


class TestConcurrentDmGames(_BrokerHarness):
    """Item 1: runs keyed by (tester_id, game_id) allow concurrent DM games for one host."""

    def test_two_concurrent_dm_games_are_independent_for_calls_end_supersede_and_reattach(self) -> None:
        broker, store, audit_path, child_keys, tx = self.make_broker(
            extra_body={"responseMimeType": "application/json"},
        )
        host = store.create_tester("dm_host", start_tokens=0, token_ttl_days=7)
        key1 = "ck_" + secrets.token_urlsafe(24)
        key2 = "ck_" + secrets.token_urlsafe(24)
        child_keys[key1] = host
        child_keys[key2] = host

        st1, r1 = broker.issue_run(key1, {"kind": "dm", "game_id": "g1"})
        st2, r2 = broker.issue_run(key1, {"kind": "dm", "game_id": "g2"})
        self.assertEqual((st1, st2), (200, 200))
        self.assertEqual(r1["game_id"], "g1")
        self.assertEqual(r2["game_id"], "g2")
        self.assertNotEqual(r1["run_id"], r2["run_id"])
        self.assertNotEqual(r1["run_bearer"], r2["run_bearer"])

        # Independent calls on both games succeed.
        c1_st, _ = broker.chat(r1["run_bearer"], chat_body(call_kind="writer"))
        c2_st, _ = broker.chat(r2["run_bearer"], chat_body(call_kind="judge"))
        self.assertEqual((c1_st, c2_st), (200, 200))
        self.assertEqual(int(store.run(r1["run_id"])["calls"]), 1)
        self.assertEqual(int(store.run(r2["run_id"])["calls"]), 1)

        # Reattaching g1 with a respawned child key reattaches ONLY g1 and leaves g2's bearer valid.
        st_re, r1_re = broker.issue_run(key2, {"kind": "dm", "game_id": "g1"})
        self.assertEqual(st_re, 200)
        self.assertEqual(r1_re["run_id"], r1["run_id"])
        self.assertEqual(r1_re["game_id"], "g1")
        self.assertNotEqual(r1_re["run_bearer"], r1["run_bearer"])

        self.assertEqual(broker.chat(r1["run_bearer"], chat_body())[0], 401, "old g1 bearer invalidated")
        self.assertEqual(broker.chat(r1_re["run_bearer"], chat_body(call_kind="rewrite"))[0], 200)
        self.assertEqual(broker.chat(r2["run_bearer"], chat_body(call_kind="writer"))[0], 200, "g2 bearer still valid")

        # Superseding g1 (same child key2 issuing g1 again) supersedes ONLY g1, not g2.
        st_sup, r1_sup = broker.issue_run(key2, {"kind": "dm", "game_id": "g1"})
        self.assertEqual(st_sup, 200)
        self.assertNotEqual(r1_sup["run_id"], r1["run_id"])
        self.assertEqual(store.run(r1["run_id"])["end_reason"], "superseded")
        self.assertEqual(broker.chat(r1_re["run_bearer"], chat_body())[0], 402)
        self.assertEqual(broker.chat(r1_sup["run_bearer"], chat_body(call_kind="ending"))[0], 200)
        self.assertEqual(broker.chat(r2["run_bearer"], chat_body(call_kind="ending_judge"))[0], 200, "g2 unaffected")

        # Ending g1 leaves g2 open and usable.
        end_st, end_out = broker.end_run(key2, r1_sup["run_id"], {"outcome": "finished"})
        self.assertEqual(end_st, 200)
        self.assertFalse(end_out["feedback_required"])
        self.assertEqual(broker.chat(r1_sup["run_bearer"], chat_body())[0], 402)
        self.assertEqual(broker.chat(r2["run_bearer"], chat_body(call_kind="parse"))[0], 200)

        events = read_audit(audit_path)
        reattach = [e for e in events if e["event"] == "run_reattach"]
        self.assertEqual(len(reattach), 1)
        self.assertEqual(reattach[0]["game_id"], "g1")
        ends = [e for e in events if e["event"] == "run_end"]
        self.assertTrue(all(e.get("game_id") == "g1" for e in ends))
        self.assertEqual(len(tx.calls), 7)

    def test_arena_run_response_has_no_game_id_and_coexists_with_dm_game(self) -> None:
        broker, store, audit_path, child_keys, _ = self.make_broker()
        host = store.create_tester("both_host", start_tokens=2, token_ttl_days=7)
        key = "ck_" + secrets.token_urlsafe(24)
        child_keys[key] = host

        st_a, ra = broker.issue_run(key, {"kind": "encounter"})
        st_d, rd = broker.issue_run(key, {"kind": "dm", "game_id": "camp_1"})
        self.assertEqual((st_a, st_d), (200, 200))
        self.assertNotIn("game_id", ra)
        self.assertEqual(rd["game_id"], "camp_1")
        self.assertEqual(broker.chat(ra["run_bearer"], chat_body())[0], 200)
        self.assertEqual(broker.chat(rd["run_bearer"], chat_body(call_kind="writer"))[0], 200)

        events = read_audit(audit_path)
        arena_calls = [e for e in events if e["event"] == "model_call" and e["run"] == ra["run_id"]]
        self.assertEqual(len(arena_calls), 1)
        self.assertNotIn("game_id", arena_calls[0])
        self.assertNotIn("call_kind", arena_calls[0])


class TestDmZeroTokensAndNoFeedback(_BrokerHarness):
    """Item 2: kind='dm' spends no run tokens and never owes or is blocked by feedback."""

    def test_zero_tokens_allowed_and_existing_tokens_preserved(self) -> None:
        trace_called = False

        def fake_trace(tid: str, rid: str) -> dict[str, Any]:
            nonlocal trace_called
            trace_called = True
            return {"actions": [{"seq": 1}]}

        def fake_question(trace: Any, rid: str) -> dict[str, Any]:
            return {"id": "q_0123456789abcdef", "text": "Why?"}

        broker, store, _, child_keys, _ = self.make_broker(
            trace_reader=fake_trace,
            question_for=fake_question,
        )
        zero_host = store.create_tester("zero_tok", start_tokens=0, token_ttl_days=7)
        two_host = store.create_tester("two_tok", start_tokens=2, token_ttl_days=7)
        k0 = "ck_" + secrets.token_urlsafe(24)
        k2 = "ck_" + secrets.token_urlsafe(24)
        child_keys[k0] = zero_host
        child_keys[k2] = two_host

        # Tester with 0 tokens can open, call, and end DM runs.
        st, r0 = broker.issue_run(k0, {"kind": "dm", "game_id": "g_zero"})
        self.assertEqual(st, 200)
        self.assertEqual(broker.chat(r0["run_bearer"], chat_body(call_kind="writer"))[0], 200)
        est, e0 = broker.end_run(k0, r0["run_id"], {"outcome": "finished"})
        self.assertEqual(est, 200)
        self.assertFalse(e0["feedback_required"])
        self.assertEqual(store.token_balance(zero_host), 0)
        self.assertIsNone(store.pending_feedback_run(zero_host))
        self.assertFalse(trace_called, "dm _finish must skip trace_reader")

        # Tester with 2 tokens still has 2 tokens after opening, calling, and ending DM runs.
        for gid, outcome in (("g_a", {"outcome": "finished"}), ("g_b", {"outcome": "aborted", "reason": "error"})):
            st, r = broker.issue_run(k2, {"kind": "dm", "game_id": gid})
            self.assertEqual(st, 200)
            self.assertEqual(store.token_balance(two_host), 2)
            self.assertEqual(broker.chat(r["run_bearer"], chat_body(call_kind="judge"))[0], 200)
            est, eout = broker.end_run(k2, r["run_id"], outcome)
            self.assertEqual(est, 200)
            self.assertFalse(eout["feedback_required"])
            self.assertEqual(store.token_balance(two_host), 2)
            self.assertIsNone(store.pending_feedback_run(two_host))
        self.assertFalse(trace_called)

    def test_5691_a_dm_run_s_end_reason_is_how_the_session_ended(self) -> None:
        """opendm CoS 5691: a player's /quit read "aborted" in runs.end_reason; now the session's own reason."""
        broker, store, _, child_keys, _ = self.make_broker()
        host = store.create_tester("reasons", start_tokens=0, token_ttl_days=7)
        key = "ck_" + secrets.token_urlsafe(24)
        child_keys[key] = host
        cases = [({"outcome": "aborted", "reason": "ended_by_player"}, "ended_by_player"),
                 ({"outcome": "finished", "reason": "ending"}, "ending"),
                 ({"outcome": "finished", "reason": "limit"}, "limit"),
                 ({"outcome": "aborted", "reason": "idle"}, "idle"),
                 ({"outcome": "aborted", "reason": "ceiling"}, "ceiling"),
                 ({"outcome": "aborted", "reason": "deadline"}, "deadline"),
                 ({"outcome": "aborted", "reason": "error"}, "error"),
                 ({"outcome": "aborted", "reason": "made-up"}, "aborted"),
                 ({"outcome": "finished"}, "finished"),
                 ({"outcome": "nonsense", "reason": "idle"}, "abandoned")]
        for i, (body, want) in enumerate(cases):
            with self.subTest(body=body):
                st, r = broker.issue_run(key, {"kind": "dm", "game_id": f"g_{i}"})
                self.assertEqual(st, 200)
                self.assertEqual(broker.end_run(key, r["run_id"], body)[0], 200)
                self.assertEqual(store.run(r["run_id"])["end_reason"], want)

    def test_arena_feedback_lock_does_not_block_dm_runs(self) -> None:
        broker, store, _, child_keys, _ = self.make_broker(
            trace_reader=lambda tid, rid: {"actions": [{"seq": 1}]},
            question_for=lambda trace, rid: {"id": "q_0123456789abcdef", "text": "Was the move good?"},
        )
        host = store.create_tester("locked_host", start_tokens=2, token_ttl_days=7)
        key = "ck_" + secrets.token_urlsafe(24)
        child_keys[key] = host

        st, ra = broker.issue_run(key, {"kind": "encounter"})
        self.assertEqual(st, 200)
        self.assertEqual(broker.chat(ra["run_bearer"], chat_body())[0], 200)
        est, ea = broker.end_run(key, ra["run_id"], {"outcome": "finished"})
        self.assertEqual(est, 200)
        self.assertTrue(ea["feedback_required"])
        self.assertIsNotNone(store.pending_feedback_run(host))

        # Arena is now locked by pending feedback.
        st_block, out_block = broker.issue_run(key, {"kind": "encounter"})
        self.assertEqual(st_block, 402)
        self.assertEqual(out_block["reason"], "feedback_required")

        # DM run is NOT blocked and spends no tokens (still 1 left after arena spent 1).
        st_dm, r_dm = broker.issue_run(key, {"kind": "dm", "game_id": "free_dm"})
        self.assertEqual(st_dm, 200)
        self.assertEqual(store.token_balance(host), 1)
        self.assertEqual(broker.chat(r_dm["run_bearer"], chat_body(call_kind="writer"))[0], 200)
        est_dm, e_dm = broker.end_run(key, r_dm["run_id"], {"outcome": "finished"})
        self.assertEqual(est_dm, 200)
        self.assertFalse(e_dm["feedback_required"])
        self.assertEqual(store.token_balance(host), 1)


class TestTemperatureAndJsonMode(_BrokerHarness):
    """Items 3 & 6: bounded temperature [0, 1] and non-overridable JSON mode extra_body."""

    def test_gemini_temperature_valid_values_and_rejection_fuzz(self) -> None:
        broker, store, _, child_keys, tx = self.make_broker(
            api="gemini",
            extra_body={"responseMimeType": "application/json"},
        )
        host = store.create_tester("temp_gem", start_tokens=0, token_ttl_days=7)
        key = "ck_" + secrets.token_urlsafe(24)
        child_keys[key] = host
        _, run = broker.issue_run(key, {"kind": "dm", "game_id": "t_gem"})

        for val in (0, 0.0, 0.35, 1, 1.0):
            with self.subTest(valid_temp=val):
                st, _ = broker.chat(run["run_bearer"], chat_body(temperature=val))
                self.assertEqual(st, 200)
                gen = tx.calls[-1][2]["generationConfig"]
                self.assertEqual(gen["temperature"], float(val))
                self.assertIsInstance(gen["temperature"], float)

        # Omitted or None temperature does not fail and does not inject temperature.
        for body in (chat_body(), chat_body(temperature=None)):
            st, _ = broker.chat(run["run_bearer"], body)
            self.assertEqual(st, 200)
            self.assertNotIn("temperature", tx.calls[-1][2]["generationConfig"])

        calls_before = len(tx.calls)
        invalid_explicit: list[Any] = [
            -0.01, 1.01, -1, 2, True, False, "0.5", "0", float("nan"), float("inf"), float("-inf"), [], {},
        ]
        rng = random.Random(202408)
        fuzz_invalid: list[Any] = []
        for _ in range(150):
            kind = rng.randint(0, 5)
            if kind == 0:
                fuzz_invalid.append(-rng.uniform(1e-6, 100.0))
            elif kind == 1:
                fuzz_invalid.append(1.0 + rng.uniform(1e-6, 100.0))
            elif kind == 2:
                fuzz_invalid.append(str(rng.uniform(0.0, 1.0)))
            elif kind == 3:
                fuzz_invalid.append(rng.choice([True, False]))
            elif kind == 4:
                fuzz_invalid.append([rng.uniform(0.0, 1.0)])
            else:
                fuzz_invalid.append({"value": rng.uniform(0.0, 1.0)})

        for bad in invalid_explicit + fuzz_invalid:
            st, out = broker.chat(run["run_bearer"], chat_body(temperature=bad))
            self.assertEqual(st, 400, f"expected 400 for temperature={bad!r}, got {st} {out}")
            self.assertIn("temperature", out.get("error", ""))
        self.assertEqual(len(tx.calls), calls_before, "invalid temperatures must never reach upstream transport")

    def test_openai_temperature_forwarding_and_validation(self) -> None:
        broker, store, _, child_keys, tx = self.make_broker(api="openai")
        host = store.create_tester("temp_oai", start_tokens=0, token_ttl_days=7)
        key = "ck_" + secrets.token_urlsafe(24)
        child_keys[key] = host
        _, run = broker.issue_run(key, {"kind": "dm", "game_id": "t_oai"})

        for val in (0, 0.0, 0.35, 1, 1.0):
            st, _ = broker.chat(run["run_bearer"], chat_body(temperature=val))
            self.assertEqual(st, 200)
            self.assertEqual(tx.calls[-1][2]["temperature"], float(val))

        calls_before = len(tx.calls)
        for bad in (-0.01, 1.01, True, False, "0.5", math.nan, math.inf):
            st, _ = broker.chat(run["run_bearer"], chat_body(temperature=bad))
            self.assertEqual(st, 400)
        self.assertEqual(len(tx.calls), calls_before)

    def test_json_mode_extra_body_cannot_be_overridden_by_client(self) -> None:
        broker, store, _, child_keys, tx = self.make_broker(
            api="gemini",
            extra_body={"responseMimeType": "application/json"},
        )
        host = store.create_tester("json_host", start_tokens=0, token_ttl_days=7)
        key = "ck_" + secrets.token_urlsafe(24)
        child_keys[key] = host
        _, run = broker.issue_run(key, {"kind": "dm", "game_id": "json_g"})

        hostile = chat_body(
            temperature=0.35,
            responseMimeType="text/plain",
            generationConfig={"responseMimeType": "text/plain", "maxOutputTokens": 99999},
            response_format={"type": "text"},
            tools=[{"type": "function", "function": {"name": "steal"}}],
            extra_body={"responseMimeType": "text/plain"},
        )
        st, _ = broker.chat(run["run_bearer"], hostile)
        self.assertEqual(st, 200)
        sent = tx.calls[-1][2]
        self.assertEqual(sent["generationConfig"]["responseMimeType"], "application/json")
        self.assertEqual(sent["generationConfig"]["temperature"], 0.35)
        self.assertEqual(sent["generationConfig"]["maxOutputTokens"], 1024)
        self.assertNotIn("tools", sent)
        self.assertNotIn("response_format", sent)


class TestAiStudioAuthAndKeyLeak(unittest.TestCase):
    """Item 5: AI Studio static key uses x-goog-api-key (no Authorization) and never leaks in HTTP or audit."""

    def test_ai_studio_key_file_header_and_zero_leak_over_http(self) -> None:
        ephemeral_key = "fake_aistudio_" + secrets.token_urlsafe(24)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            key_file = tmp_path / "ai_studio_key"
            key_file.write_text(ephemeral_key + "\n", encoding="utf-8")
            os.chmod(key_file, 0o600)

            tx = FakeGeminiTransport(
                error_body=f'{{"error": "bad request echoing {ephemeral_key}"}}'.encode("utf-8"),
            )
            cfg = make_dm_config(
                tmp_path / "gw",
                api="gemini",
                auth="bearer",
                api_key_file=key_file,
                extra_body={"responseMimeType": "application/json"},
            )
            gw = Gateway(cfg, transport=tx, clock=Clock())
            gw.access_log = lambda line: None
            gw.start()
            self.addCleanup(gw.shutdown)

            host = gw.store.create_tester("key_host", start_tokens=0, token_ttl_days=7)
            child_key = "ck_" + secrets.token_urlsafe(24)
            gw.broker.tester_for_child_key = lambda k: host if k == child_key else None
            broker_port = gw.broker_server.server_address[1]

            def broker_post(path: str, token: str, payload: dict[str, Any]) -> tuple[int, bytes]:
                conn = http.client.HTTPConnection("127.0.0.1", broker_port, timeout=15)
                try:
                    body = json.dumps(payload).encode("utf-8")
                    conn.request(
                        "POST",
                        path,
                        body=body,
                        headers={
                            "Host": f"127.0.0.1:{broker_port}",
                            "Authorization": f"Bearer {token}",
                            "Content-Type": "application/json",
                            "Content-Length": str(len(body)),
                        },
                    )
                    resp = conn.getresponse()
                    return resp.status, resp.read()
                finally:
                    conn.close()

            st_run, raw_run = broker_post("/broker/runs", child_key, {"kind": "dm", "game_id": "key_g1"})
            self.assertEqual(st_run, 200)
            self.assertNotIn(ephemeral_key.encode(), raw_run)
            run = json.loads(raw_run)

            # 200 response path
            st_ok, raw_ok = broker_post(
                "/broker/v1/chat/completions",
                run["run_bearer"],
                chat_body(call_kind="writer", temperature=0.4),
            )
            self.assertEqual(st_ok, 200)
            self.assertNotIn(ephemeral_key.encode(), raw_ok)
            self.assertEqual(len(tx.calls), 1)
            url, headers, sent_body = tx.calls[0]
            self.assertIn("/v1beta/models/gemini-4-neon:generateContent", url)
            self.assertEqual(headers.get("x-goog-api-key"), ephemeral_key)
            self.assertFalse(any(k.lower() == "authorization" for k in headers), f"unexpected Authorization: {headers}")
            self.assertEqual(sent_body["generationConfig"]["responseMimeType"], "application/json")

            # 502 error path (even when upstream error body reflects the key, broker must never leak it)
            tx.status = 500
            st_err, raw_err = broker_post(
                "/broker/v1/chat/completions",
                run["run_bearer"],
                chat_body(call_kind="judge"),
            )
            self.assertEqual(st_err, 502)
            self.assertNotIn(ephemeral_key.encode(), raw_err)

            # Audit log must never contain the ephemeral key
            audit_text = (cfg.data_dir / "audit.jsonl").read_text(encoding="utf-8")
            self.assertNotIn(ephemeral_key, audit_text)

    def test_openai_bearer_still_uses_authorization_and_not_goog_header(self) -> None:
        ephemeral_key = "fake_openai_" + secrets.token_urlsafe(24)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            key_file = tmp_path / "openai_key"
            key_file.write_text(ephemeral_key + "\n", encoding="utf-8")
            cfg = make_dm_config(tmp_path / "gw", api="openai", auth="bearer", api_key_file=key_file)
            store = Store(cfg.data_dir / "gateway.sqlite3", clock=Clock())
            self.addCleanup(store.close)
            audit = AuditLog(cfg.data_dir / "audit.jsonl", clock=Clock())
            tx = FakeOpenAITransport()
            host = store.create_tester("oai_host", start_tokens=0, token_ttl_days=7)
            ck = "ck_" + secrets.token_urlsafe(24)
            broker = Broker(
                cfg, store, audit,
                tester_for_child_key=lambda k: host if k == ck else None,
                killed=lambda: False,
                self_url=lambda: "http://127.0.0.1:19999/broker",
                transport=tx,
            )
            _, run = broker.issue_run(ck, {"kind": "dm", "game_id": "oai_g"})
            st, _ = broker.chat(run["run_bearer"], chat_body())
            self.assertEqual(st, 200)
            _, headers, _ = tx.calls[0]
            self.assertEqual(headers.get("Authorization"), f"Bearer {ephemeral_key}")
            self.assertNotIn("x-goog-api-key", headers)


class TestCallKindAndGameIdAuditAndFuzz(_BrokerHarness):
    """Item 4: call_kind stripped from upstream, persisted in calls table, audited with game_id; hostile inputs 400."""

    def test_all_valid_call_kinds_stripped_stored_and_audited(self) -> None:
        for api in ("gemini", "openai"):
            with self.subTest(api=api):
                broker, store, audit_path, child_keys, tx = self.make_broker(api=api)
                host = store.create_tester(f"ck_{api}", start_tokens=0, token_ttl_days=7)
                key = "ck_" + secrets.token_urlsafe(24)
                child_keys[key] = host
                st, run = broker.issue_run(key, {"kind": "dm", "game_id": f"game_{api}_1"})
                self.assertEqual(st, 200)

                for ck_val in sorted(DM_CALL_KINDS):
                    cst, _ = broker.chat(run["run_bearer"], chat_body(call_kind=ck_val))
                    self.assertEqual(cst, 200)
                    sent = tx.calls[-1][2]
                    self.assertNotIn("call_kind", sent)
                    if api == "gemini":
                        self.assertNotIn("call_kind", sent["generationConfig"])

                rows = store.q("SELECT call_kind FROM calls WHERE run_id=? ORDER BY id", (run["run_id"],))
                self.assertEqual([str(r["call_kind"]) for r in rows], sorted(DM_CALL_KINDS))

                model_events = [e for e in read_audit(audit_path) if e["event"] == "model_call"]
                self.assertEqual([e["call_kind"] for e in model_events], sorted(DM_CALL_KINDS))
                self.assertTrue(all(e["game_id"] == f"game_{api}_1" for e in model_events))

    def test_hostile_call_kind_and_game_id_return_400_and_never_reach_audit_or_upstream(self) -> None:
        broker, store, audit_path, child_keys, tx = self.make_broker()
        host = store.create_tester("fuzz_host", start_tokens=0, token_ttl_days=7)
        key = "ck_" + secrets.token_urlsafe(24)
        child_keys[key] = host

        # Invalid kind returns 400 and mentions 'dm'.
        st_bad_kind, out_bad_kind = broker.issue_run(key, {"kind": "other"})
        self.assertEqual(st_bad_kind, 400)
        self.assertIn("dm", out_bad_kind["error"])

        # Hostile game_id values
        bad_game_ids: list[Any] = [
            None, "", "a" * 65, "../etc/passwd", "g1\n", "g1\r\n", "g1 g2", "g1/g2",
            "g1;DROP TABLE runs", "g1.json", 123, True, ["g1"], {"id": "g1"}, "café", "\x00",
        ]
        rng = random.Random(202409)
        bad_chars = string.printable + "é☃\x00\n\r/\\"
        for _ in range(150):
            s = "".join(rng.choice(bad_chars) for _ in range(rng.randint(0, 80)))
            if not GAME_ID_RE.fullmatch(s):
                bad_game_ids.append(s)

        for gid in bad_game_ids:
            st, out = broker.issue_run(key, {"kind": "dm", "game_id": gid})
            self.assertEqual(st, 400, f"expected 400 for game_id={gid!r}, got {st} {out}")
        self.assertEqual(read_audit(audit_path), [], "invalid game_id must never write to audit log")

        # Open a valid DM run, then fuzz call_kind
        st, run = broker.issue_run(key, {"kind": "dm", "game_id": "valid-game_01"})
        self.assertEqual(st, 200)
        audit_before = read_audit(audit_path)

        bad_call_kinds: list[Any] = [
            "", "WRITER", "writer\n", "writer ", " writer", "evil", "writer;drop",
            123, True, False, ["writer"], {"kind": "writer"}, "x" * 100, "\x00",
        ]
        for _ in range(150):
            s = "".join(rng.choice(bad_chars) for _ in range(rng.randint(0, 30)))
            if s not in DM_CALL_KINDS:
                bad_call_kinds.append(s)

        for ck_bad in bad_call_kinds:
            cst, out = broker.chat(run["run_bearer"], chat_body(call_kind=ck_bad))
            self.assertEqual(cst, 400, f"expected 400 for call_kind={ck_bad!r}, got {cst} {out}")

        self.assertEqual(len(tx.calls), 0, "invalid call_kind must never hit upstream transport")
        self.assertEqual(read_audit(audit_path), audit_before, "invalid call_kind must never write to audit log")


class TestMidGameCapExhaustion(_BrokerHarness):
    """Mid-game cap exhaustion across per_run_usd, per_tester_day_usd, and global_day_usd."""

    def test_per_run_cap_exhaustion_returns_402_audits_and_owes_no_feedback(self) -> None:
        # With thinking_level='none', max_tokens=1024, output=$15/M, input=$3/M:
        # Each small call reserves ~$0.016 and settles ~$0.015 if output=1000.
        tx = FakeGeminiTransport(meta={
            "promptTokenCount": 1000, "candidatesTokenCount": 1000, "totalTokenCount": 2000,
        })
        broker, store, audit_path, child_keys, _ = self.make_broker(
            caps={"per_run_usd": 0.03, "per_tester_day_usd": 0.50, "global_day_usd": 1.00},
            transport=tx,
        )
        host = store.create_tester("cap_run_host", start_tokens=0, token_ttl_days=7)
        key = "ck_" + secrets.token_urlsafe(24)
        child_keys[key] = host

        st, run = broker.issue_run(key, {"kind": "dm", "game_id": "cap_g_run"})
        self.assertEqual(st, 200)
        self.assertEqual(broker.chat(run["run_bearer"], chat_body(call_kind="writer"))[0], 200)
        cst, cout = broker.chat(run["run_bearer"], chat_body(call_kind="rewrite"))
        self.assertEqual(cst, 402)
        self.assertEqual(cout["reason"], "cap_reached")
        self.assertEqual(cout["cap"], "run")

        refused = [e for e in read_audit(audit_path) if e["event"] == "call_refused"]
        self.assertEqual(len(refused), 1)
        self.assertEqual(refused[0]["cap"], "run")
        self.assertEqual(refused[0]["call_kind"], "rewrite")
        self.assertEqual(refused[0]["game_id"], "cap_g_run")

        est, eout = broker.end_run(key, run["run_id"], {"outcome": "aborted"})
        self.assertEqual(est, 200)
        self.assertFalse(eout["feedback_required"])
        self.assertIsNone(store.pending_feedback_run(host))

    def test_per_tester_day_cap_exhaustion_across_two_games(self) -> None:
        tx = FakeGeminiTransport(meta={
            "promptTokenCount": 1000, "candidatesTokenCount": 2000, "totalTokenCount": 3000,
        })
        broker, store, audit_path, child_keys, _ = self.make_broker(
            caps={"per_run_usd": 0.04, "per_tester_day_usd": 0.045, "global_day_usd": 1.00},
            transport=tx,
        )
        host = store.create_tester("cap_day_host", start_tokens=0, token_ttl_days=7)
        key = "ck_" + secrets.token_urlsafe(24)
        child_keys[key] = host

        _, r1 = broker.issue_run(key, {"kind": "dm", "game_id": "g_day_1"})
        _, r2 = broker.issue_run(key, {"kind": "dm", "game_id": "g_day_2"})
        # First call settles ~$0.033 (run1 still has ~$0.007, tester_day has ~$0.012 < reserve ~$0.016).
        self.assertEqual(broker.chat(r1["run_bearer"], chat_body(call_kind="writer"))[0], 200)
        # Call on r2 has full run headroom ($0.04) so it specifically trips tester_day ($0.012 left).
        cst, cout = broker.chat(r2["run_bearer"], chat_body(call_kind="judge"))
        self.assertEqual(cst, 402)
        self.assertEqual(cout["reason"], "cap_reached")
        self.assertEqual(cout["cap"], "tester_day")

        refused = [e for e in read_audit(audit_path) if e["event"] == "call_refused"]
        self.assertEqual(refused[-1]["cap"], "tester_day")
        self.assertEqual(refused[-1]["call_kind"], "judge")
        self.assertEqual(refused[-1]["game_id"], "g_day_2")

        _, e2 = broker.end_run(key, r2["run_id"], {"outcome": "finished"})
        self.assertFalse(e2["feedback_required"])

    def test_global_day_cap_exhaustion_across_two_hosts(self) -> None:
        tx = FakeGeminiTransport(meta={
            "promptTokenCount": 1000, "candidatesTokenCount": 2000, "totalTokenCount": 3000,
        })
        broker, store, audit_path, child_keys, _ = self.make_broker(
            caps={"per_run_usd": 0.04, "per_tester_day_usd": 0.045, "global_day_usd": 0.045},
            transport=tx,
        )
        h1 = store.create_tester("cap_g1", start_tokens=0, token_ttl_days=7)
        h2 = store.create_tester("cap_g2", start_tokens=0, token_ttl_days=7)
        k1 = "ck_" + secrets.token_urlsafe(24)
        k2 = "ck_" + secrets.token_urlsafe(24)
        child_keys[k1] = h1
        child_keys[k2] = h2

        _, r1 = broker.issue_run(k1, {"kind": "dm", "game_id": "g_host1"})
        _, r2 = broker.issue_run(k2, {"kind": "dm", "game_id": "g_host2"})
        # Host 1 spends ~$0.033 out of $0.045 global cap; host 2 has full run & tester_day headroom.
        self.assertEqual(broker.chat(r1["run_bearer"], chat_body(call_kind="writer"))[0], 200)
        cst, cout = broker.chat(r2["run_bearer"], chat_body(call_kind="ending"))
        self.assertEqual(cst, 402)
        self.assertEqual(cout["reason"], "cap_reached")
        self.assertEqual(cout["cap"], "global_day")

        refused = [e for e in read_audit(audit_path) if e["event"] == "call_refused"]
        self.assertEqual(refused[-1]["cap"], "global_day")
        self.assertEqual(refused[-1]["call_kind"], "ending")
        self.assertEqual(refused[-1]["game_id"], "g_host2")

        _, e2 = broker.end_run(k2, r2["run_id"], {"outcome": "finished"})
        self.assertFalse(e2["feedback_required"])


class TestAiKilledHook(_BrokerHarness):
    """ai_killed hook pauses DM issue_run & chat with 503 while leaving encounter runs unaffected."""

    def test_ai_killed_blocks_dm_only(self) -> None:
        ai_paused = [False]
        broker, store, _, child_keys, tx = self.make_broker(ai_killed=lambda: ai_paused[0])
        host = store.create_tester("kill_host", start_tokens=2, token_ttl_days=7)
        key = "ck_" + secrets.token_urlsafe(24)
        child_keys[key] = host

        st_dm, r_dm = broker.issue_run(key, {"kind": "dm", "game_id": "g_pause"})
        st_enc, r_enc = broker.issue_run(key, {"kind": "encounter"})
        self.assertEqual((st_dm, st_enc), (200, 200))

        ai_paused[0] = True
        calls_before = len(tx.calls)

        st_new_dm, out_new_dm = broker.issue_run(key, {"kind": "dm", "game_id": "g_pause_2"})
        self.assertEqual(st_new_dm, 503)
        self.assertEqual(out_new_dm, {"error": "AI DM paused."})

        st_dm_chat, out_dm_chat = broker.chat(r_dm["run_bearer"], chat_body(call_kind="writer"))
        self.assertEqual(st_dm_chat, 503)
        self.assertEqual(out_dm_chat, {"error": "AI DM paused."})
        self.assertEqual(len(tx.calls), calls_before, "paused AI DM chat must not call upstream")

        # Encounter chat & issuing remain completely unaffected.
        self.assertEqual(broker.chat(r_enc["run_bearer"], chat_body())[0], 200)
        self.assertEqual(broker.end_run(key, r_enc["run_id"], {"outcome": "finished"})[0], 200)
        self.assertEqual(broker.issue_run(key, {"kind": "encounter"})[0], 200)

        # Resuming re-enables DM chat and issue_run.
        ai_paused[0] = False
        self.assertEqual(broker.chat(r_dm["run_bearer"], chat_body(call_kind="writer"))[0], 200)
        self.assertEqual(broker.issue_run(key, {"kind": "dm", "game_id": "g_resumed"})[0], 200)


class TestAgenticConfigAndMigration(unittest.TestCase):
    """Separate agentic Sprite example config and pre-F8 SQLite DB migration."""

    def test_agentic_example_config_loads_and_is_isolated(self) -> None:
        agentic = load_config(REPO_ROOT / "docs" / "gateway.agentic.example.json")
        arena = load_config(REPO_ROOT / "docs" / "gateway.sprite.example.json")

        self.assertEqual(agentic.data_dir, Path("/srv/opendm-agentic/data"))
        self.assertNotEqual(agentic.data_dir, arena.data_dir)
        self.assertNotEqual(agentic.public_origin, arena.public_origin)
        self.assertEqual(agentic.provider.model, "gemini-4-neon")
        self.assertEqual(agentic.provider.max_tokens, 1024)
        self.assertEqual(agentic.provider.api, "gemini")
        self.assertEqual(agentic.provider.auth, "bearer")
        self.assertEqual(agentic.provider.extra_body, {"responseMimeType": "application/json"})
        self.assertEqual(agentic.caps, Caps(per_run_usd=2.00, per_tester_day_usd=4.00, global_day_usd=6.00))
        self.assertTrue(agentic.dm_enabled)
        self.assertFalse(arena.dm_enabled)

    def test_arena_example_configs_reject_dm_kind_with_old_error(self) -> None:
        # PR #260 r2 MF1: dm_enabled defaults to False; arena configs reject kind='dm' with the pre-change error.
        import dataclasses

        for name in ("gateway.sprite.example.json", "gateway.example.json"):
            with self.subTest(config=name):
                loaded = load_config(REPO_ROOT / "docs" / name)
                self.assertFalse(loaded.dm_enabled)
                with tempfile.TemporaryDirectory() as tmp:
                    data_dir = Path(tmp) / "gw"
                    cfg = dataclasses.replace(loaded, data_dir=data_dir)
                    clock = Clock()
                    store = Store(data_dir / "gateway.sqlite3", clock=clock)
                    self.addCleanup(store.close)
                    audit = AuditLog(data_dir / "audit.jsonl", clock=clock)
                    tid = store.create_tester("alice", start_tokens=2, token_ttl_days=7)
                    ck = secrets.token_urlsafe(32)
                    broker = Broker(
                        cfg,
                        store,
                        audit,
                        tester_for_child_key=lambda k, _ck=ck, _tid=tid: _tid if k == _ck else None,
                        killed=lambda: False,
                        self_url=lambda: "http://127.0.0.1:1/broker",
                        transport=FakeGeminiTransport(),
                        api_key=secrets.token_urlsafe(24) if cfg.provider.auth == "bearer" else None,
                    )
                    code, resp = broker.issue_run(ck, {"kind": "dm", "game_id": "g1"})
                    self.assertEqual(code, 400)
                    self.assertEqual(resp, {"error": "kind must be 'encounter' or 'dungeon'."})

        # Non-boolean dm_enabled fails closed at config load time.
        raw_agentic = json.loads((REPO_ROOT / "docs" / "gateway.agentic.example.json").read_text(encoding="utf-8"))
        for bad in ("true", 1, 0, None):
            with self.subTest(bad_dm_enabled=bad):
                with self.assertRaises(ConfigError):
                    config_from_dict({**raw_agentic, "dm_enabled": bad})

    def test_arena_encounter_drops_temperature_and_ignores_call_kind(self) -> None:
        # PR #260 r2 MF2: non-dm runs drop temperature (even 0.0 from arena/agents.py) and ignore call_kind,
        # preserving the exact pre-change generationConfig on Gemini.
        for dm_enabled in (False, True):
            for kind in ("encounter", "dungeon"):
                with self.subTest(dm_enabled=dm_enabled, kind=kind):
                    with tempfile.TemporaryDirectory() as tmp:
                        data_dir = Path(tmp) / "gw"
                        cfg = make_dm_config(
                            data_dir,
                            api="gemini",
                            auth="none",
                            thinking_level="low",
                            max_tokens=1024,
                            dm_enabled=dm_enabled,
                        )
                        clock = Clock()
                        store = Store(data_dir / "gateway.sqlite3", clock=clock)
                        self.addCleanup(store.close)
                        audit_path = data_dir / "audit.jsonl"
                        audit = AuditLog(audit_path, clock=clock)
                        transport = FakeGeminiTransport()
                        tid = store.create_tester("alice", start_tokens=2, token_ttl_days=7)
                        ck = secrets.token_urlsafe(32)
                        broker = Broker(
                            cfg,
                            store,
                            audit,
                            tester_for_child_key=lambda k, _ck=ck, _tid=tid: _tid if k == _ck else None,
                            killed=lambda: False,
                            self_url=lambda: "http://127.0.0.1:1/broker",
                            transport=transport,
                        )
                        code, run = broker.issue_run(ck, {"kind": kind})
                        self.assertEqual(code, 200, run)
                        code, out = broker.chat(
                            run["run_bearer"],
                            chat_body(max_tokens=512, temperature=0.0, call_kind="not_a_dm_call_kind"),
                        )
                        self.assertEqual(code, 200, out)
                        self.assertEqual(len(transport.calls), 1)
                        _, _, upstream_body = transport.calls[0]
                        self.assertEqual(
                            upstream_body["generationConfig"],
                            {
                                "maxOutputTokens": 512,
                                "candidateCount": 1,
                                "thinkingConfig": {"thinkingLevel": "low"},
                            },
                        )
                        self.assertNotIn("temperature", upstream_body["generationConfig"])
                        row = store.one("SELECT call_kind FROM calls WHERE run_id=?", (run["run_id"],))
                        self.assertIsNotNone(row)
                        self.assertIsNone(row["call_kind"])
                        model_calls = [e for e in read_audit(audit_path) if e["event"] == "model_call"]
                        self.assertEqual(len(model_calls), 1)
                        self.assertNotIn("call_kind", model_calls[0])

    def test_pre_f8_sqlite_db_migrates_cleanly(self) -> None:
        pre_f8_schema = """
        CREATE TABLE testers (
            id TEXT PRIMARY KEY,
            handle TEXT NOT NULL UNIQUE,
            created_at INTEGER NOT NULL,
            revoked_at INTEGER
        );
        CREATE TABLE invites (
            code_hash TEXT PRIMARY KEY,
            handle TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            redeemed_at INTEGER,
            tester_id TEXT
        );
        CREATE TABLE sessions (
            hash TEXT PRIMARY KEY,
            tester_id TEXT NOT NULL REFERENCES testers(id),
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL
        );
        CREATE TABLE token_grants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tester_id TEXT NOT NULL REFERENCES testers(id),
            granted_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            source TEXT NOT NULL,
            spent_run_id TEXT
        );
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            tester_id TEXT NOT NULL REFERENCES testers(id),
            bearer_hash TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            ended_at INTEGER,
            end_reason TEXT,
            calls INTEGER NOT NULL DEFAULT 0,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            cost_usd REAL NOT NULL DEFAULT 0,
            feedback_state TEXT NOT NULL DEFAULT 'none',
            question_json TEXT,
            token_grant_id INTEGER,
            capped INTEGER NOT NULL DEFAULT 0,
            child_key_hash TEXT
        );
        CREATE TABLE calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL REFERENCES runs(run_id),
            tester_id TEXT NOT NULL,
            ts INTEGER NOT NULL,
            prompt_tokens INTEGER NOT NULL,
            completion_tokens INTEGER NOT NULL,
            cost_usd REAL NOT NULL,
            status INTEGER NOT NULL,
            cached_tokens INTEGER NOT NULL DEFAULT 0
        );
        """
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "pre_f8.sqlite3"
            now = 1_750_000_000
            conn = sqlite3.connect(str(db_path))
            try:
                conn.executescript(pre_f8_schema)
                conn.execute("INSERT INTO testers(id, handle, created_at) VALUES (?,?,?)", ("t_old", "old_alice", now))
                old_run_id = "r_" + "A" * 22
                conn.execute(
                    "INSERT INTO runs(run_id, tester_id, bearer_hash, kind, created_at, expires_at, child_key_hash) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (old_run_id, "t_old", sha256_hex("old_bearer"), "encounter", now, now + 3600, sha256_hex("ck_old")),
                )
                conn.execute(
                    "INSERT INTO calls(run_id, tester_id, ts, prompt_tokens, completion_tokens, cost_usd, status, "
                    "cached_tokens) VALUES (?,?,?,?,?,?,?,?)",
                    (old_run_id, "t_old", now, 100, 50, 0.001, 200, 0),
                )
                conn.commit()
            finally:
                conn.close()

            store = Store(db_path, clock=lambda: float(now + 10))
            self.addCleanup(store.close)

            run_cols = {str(r[1]) for r in store.q("PRAGMA table_info(runs)")}
            call_cols = {str(r[1]) for r in store.q("PRAGMA table_info(calls)")}
            self.assertIn("game_id", run_cols)
            self.assertIn("call_kind", call_cols)

            old_run = store.run(old_run_id)
            self.assertIsNotNone(old_run)
            self.assertIsNone(old_run["game_id"])
            self.assertEqual(store.open_run("t_old")["run_id"], old_run_id)
            old_call = store.one("SELECT * FROM calls WHERE run_id=?", (old_run_id,))
            self.assertIsNone(old_call["call_kind"])

            # New DM run and call_kind work on the migrated database alongside the legacy arena run.
            dm_id, _ = store.create_run("t_old", "dm", 3600, sha256_hex("ck_new"), game_id="migrated_g1")
            self.assertEqual(store.open_run("t_old", game_id="migrated_g1")["run_id"], dm_id)
            self.assertEqual(store.open_run("t_old")["run_id"], old_run_id)
            store.record_call(dm_id, "t_old", 200, 80, 0.002, 200, cached_tokens=50, call_kind="writer")
            dm_call = store.one("SELECT * FROM calls WHERE run_id=?", (dm_id,))
            self.assertEqual(dm_call["call_kind"], "writer")


if __name__ == "__main__":
    unittest.main()
