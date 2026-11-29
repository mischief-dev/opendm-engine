"""#190 (hosting H2, Sprite rev 2): broker auth "none", client_ip_header, a persisted global /i/ limiter, and the
retention purge. Fake provider only."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from srd2024.gateway.config import ConfigError
from srd2024.gateway.retention import purge
from srd2024.gateway.server import Gateway
from tests.test_gateway import GOOD_TEXT, Clock, FakeProvider, GatewayCase, make_config

CONNECTOR = {"base_url": "https://api.sprites.dev/v1/gateway/custom_api/conn_x/v1beta/openai", "auth": "none",
             "api_key_env": None}


class TestAuthNone(GatewayCase):
    config_over: dict[str, Any] = {"provider": CONNECTOR}

    def setUp(self) -> None:  # build without passing api_key: auth "none" must not need one
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock()
        self.provider = FakeProvider()
        self.config = make_config(Path(self.tmp.name) / "gw", **self.config_over)
        self.gw = Gateway(self.config, transport=self.provider, clock=self.clock)
        self.gw.start()
        self.addCleanup(self.gw.shutdown)
        self.port = self.gw.public_server.server_address[1]

    def test_no_key_and_no_authorization_header(self) -> None:
        self.assertIsNone(self.config.provider.read_key())
        cookie = self.join("alice")
        out = self.ai_run(cookie)
        self.assertEqual(out["statuses"], [200])
        url, headers, body = self.provider.calls[0]
        self.assertEqual(url, CONNECTOR["base_url"] + "/chat/completions")
        self.assertNotIn("Authorization", headers)
        self.assertEqual(body["model"], "gemini-4-neon", "pinning and clamps still apply")

    def test_config_rules(self) -> None:
        base = Path(self.tmp.name) / "x"
        with self.assertRaises(ConfigError):
            make_config(base, provider={**CONNECTOR, "api_key_env": "SOME_KEY"})
        with self.assertRaises(ConfigError):
            make_config(base, provider={**CONNECTOR, "auth": "basic"})
        with self.assertRaises(ConfigError):  # bearer still needs exactly one key source
            make_config(base, provider={**CONNECTOR, "auth": "bearer"})


class FakeGemini:
    """Native Gemini API stand-in: generateContent JSON, or streamGenerateContent SSE."""

    def __init__(self, meta: dict[str, int] | None = None, stream: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        self.meta = meta if meta is not None else {"promptTokenCount": 1000, "candidatesTokenCount": 40,
                                                   "thoughtsTokenCount": 160, "cachedContentTokenCount": 600,
                                                   "totalTokenCount": 1200}
        self.stream = stream

    def __call__(self, url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
        self.calls.append((url, headers, json.loads(body)))
        parts = [{"text": "secret plan", "thought": True}, {"text": "attack"}]
        if not self.stream:
            out = {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
                   "usageMetadata": self.meta, "modelVersion": "x"}
            return 200, json.dumps(out).encode()
        half = {k: v // 2 for k, v in self.meta.items()}
        chunks = [{"candidates": [{"content": {"parts": parts[:1]}}], "usageMetadata": half},
                  {"candidates": [{"content": {"parts": parts[1:]}, "finishReason": "MAX_TOKENS"}],
                   "usageMetadata": self.meta}]
        return 200, "".join(f"data: {json.dumps(c)}\r\n\r\n" for c in chunks).encode()


NATIVE = {"base_url": "https://api.sprites.dev/v1/gateway/google_gemini/conn_x", "auth": "none", "api": "gemini",
          "api_key_env": None, "thinking_level": "low", "max_tokens": 512}


class TestGeminiNative(GatewayCase):
    config_over: dict[str, Any] = {"provider": NATIVE}
    stream = False

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock()
        self.provider = FakeGemini(stream=self.stream)
        over = dict(self.config_over)
        if self.stream:
            over["provider"] = {**NATIVE, "gemini_stream": True}
        self.config = make_config(Path(self.tmp.name) / "gw", **over)
        self.gw = Gateway(self.config, transport=self.provider, clock=self.clock)
        self.gw.start()
        self.addCleanup(self.gw.shutdown)
        self.port = self.gw.public_server.server_address[1]

    def test_request_is_native_and_reply_is_openai_shaped(self) -> None:
        cookie = self.join("alice")
        out = self.ai_run(cookie)
        self.assertEqual(out["statuses"], [200])
        url, headers, body = self.provider.calls[0]
        method = "streamGenerateContent?alt=sse" if self.stream else "generateContent"
        self.assertEqual(url, f"{NATIVE['base_url']}/v1beta/models/gemini-4-neon:{method}")
        self.assertNotIn("Authorization", headers)
        self.assertEqual(set(body), {"contents", "generationConfig", "systemInstruction"}, "no tools, no model field")
        self.assertEqual(body["generationConfig"]["maxOutputTokens"], 512, "clamped from the child's 99999")
        self.assertEqual(body["generationConfig"]["thinkingConfig"], {"thinkingLevel": "low"})
        self.assertEqual([c["role"] for c in body["contents"]], ["user"])
        self.assertTrue(body["systemInstruction"]["parts"][0]["text"].startswith("x"))
        st, reply = self.gw.broker.chat(self._bearer(cookie), {"messages": [
            {"role": "system", "content": "s"}, {"role": "user", "content": "u"},
            {"role": "assistant", "content": "a"}, {"role": "user", "content": "u2"}]})
        self.assertEqual(st, 200)
        self.assertEqual(reply["choices"][0]["message"]["content"], "attack", "thought parts never reach the child")
        self.assertEqual(reply["choices"][0]["finish_reason"], "length" if self.stream else "stop")
        self.assertEqual([c["role"] for c in self.provider.calls[-1][2]["contents"]], ["user", "model", "user"])

    def _bearer(self, cookie: str) -> str:
        self.feedback(cookie)
        status, _, raw = self.req("POST", "/api/ai-run", cookie=cookie, body={"calls": 0, "skip_end": True})
        return json.loads(raw)["run_bearer"]

    def test_usage_metadata_goes_to_the_ledger(self) -> None:
        cookie = self.join("alice")
        out = self.ai_run(cookie)
        row = self.gw.store.one("SELECT * FROM calls WHERE run_id=?", (out["run"]["run_id"],))
        # prompt 1000 (600 cached), output = candidates 40 + thoughts 160 = 200 (total 1200 agrees)
        self.assertEqual((row["prompt_tokens"], row["completion_tokens"], row["cached_tokens"]), (1000, 200, 600))
        self.assertAlmostEqual(row["cost_usd"], (400 * 3 + 600 * 0.15 + 200 * 15) / 1e6)

    def test_a_larger_total_is_charged_as_output_and_missing_usage_charges_the_reservation(self) -> None:
        self.provider.meta = {"promptTokenCount": 100, "candidatesTokenCount": 10, "totalTokenCount": 500}
        cookie = self.join("alice")
        out = self.ai_run(cookie)
        row = self.gw.store.one("SELECT * FROM calls WHERE run_id=?", (out["run"]["run_id"],))
        self.assertEqual(row["completion_tokens"], 400)
        self.feedback(cookie)
        self.provider.meta = {}
        out = self.ai_run(cookie)
        row = self.gw.store.one("SELECT * FROM calls WHERE run_id=?", (out["run"]["run_id"],))
        self.assertGreater(row["cost_usd"], 0.0, "no usage on a 200: the worst-case reservation is charged")

    def test_reservation_stays_worst_case_and_stops_a_run(self) -> None:
        self.provider.meta = {"promptTokenCount": 25000, "candidatesTokenCount": 512, "thoughtsTokenCount": 2048,
                              "totalTokenCount": 27560}
        cookie = self.join("alice")
        out = self.ai_run(cookie, calls=10, prompt_chars=50000)
        self.assertEqual(out["statuses"][-1], 402)
        self.assertLessEqual(float(self.gw.store.run(out["run"]["run_id"])["cost_usd"]), 0.5)


class TestGeminiNativeStream(TestGeminiNative):
    stream = True


class _Scripted:
    """A transport that returns a fixed SSE body, or raises, for the #200 MF1 billing tests."""

    def __init__(self, body: bytes | None = None, exc: BaseException | None = None) -> None:
        self.body, self.exc, self.calls = body, exc, 0

    def __call__(self, url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return 200, self.body or b""


def _sse(*chunks: dict[str, Any]) -> bytes:
    return "".join(f"data: {json.dumps(c)}\r\n\r\n" for c in chunks).encode()


class TestStreamBilling(unittest.TestCase):
    """#200 MF1: dropped or odd Gemini streams must never be under-billed."""

    def _broker(self, transport: Any) -> tuple[Gateway, str]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        gw = Gateway(make_config(Path(tmp.name) / "gw", provider={**NATIVE, "gemini_stream": True}),
                     transport=transport, clock=Clock())
        self.addCleanup(gw.store.close)
        tid = gw.store.create_tester("t", start_tokens=1, token_ttl_days=1)
        _, bearer = gw.store.create_run(tid, "encounter", 3600, "k")
        return gw, bearer

    def _call(self, transport: Any) -> tuple[int, dict[str, Any], Any, float]:
        gw, bearer = self._broker(transport)
        status, out = gw.broker.chat(bearer, {"messages": [{"role": "user", "content": "x" * 200}]})
        row = gw.store.one("SELECT * FROM calls")
        reserve = gw.config.provider.pricing.cost(100 + 64, 512 + 2048)  # chars/2 + 64 in, max_tokens + low reserve
        self.assertEqual(gw.broker._inflight, {}, "reservation released")
        return status, out, row, reserve

    def test_a_truncated_stream_is_charged_the_full_reservation_and_502s(self) -> None:
        early = {"candidates": [{"content": {"parts": [{"text": "att"}]}}],
                 "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 1, "totalTokenCount": 11}}
        status, _, row, reserve = self._call(_Scripted(_sse(early)))
        self.assertEqual(status, 502)
        self.assertIsNotNone(row, "a ledger row is written")
        self.assertAlmostEqual(row["cost_usd"], reserve)

    def test_a_final_event_without_usage_is_charged_the_reservation(self) -> None:
        final = {"candidates": [{"content": {"parts": [{"text": "x"}]}, "finishReason": "STOP"}]}
        status, _, row, reserve = self._call(_Scripted(_sse(final)))
        self.assertEqual(status, 502)
        self.assertAlmostEqual(row["cost_usd"], reserve)

    def test_a_timeout_or_short_read_after_send_is_charged_the_reservation(self) -> None:
        import http.client
        import socket

        for exc in (socket.timeout("timed out"), TimeoutError(), http.client.IncompleteRead(b"data: {"),
                    ConnectionResetError(), RuntimeError("transport bug")):
            with self.subTest(exc=type(exc).__name__):
                status, _, row, reserve = self._call(_Scripted(exc=exc))
                self.assertEqual(status, 502)
                self.assertIsNotNone(row, "no silent skip of the ledger")
                self.assertAlmostEqual(row["cost_usd"], reserve)

    def test_only_the_final_events_usage_is_billed_not_the_max_over_chunks(self) -> None:
        early = {"candidates": [{"content": {"parts": [{"text": "a"}]}}],
                 "usageMetadata": {"promptTokenCount": 1000, "cachedContentTokenCount": 900,
                                   "candidatesTokenCount": 5, "totalTokenCount": 1005}}
        final = {"candidates": [{"content": {"parts": [{"text": "ttack"}]}, "finishReason": "STOP"}],
                 "usageMetadata": {"promptTokenCount": 1000, "cachedContentTokenCount": 100,
                                   "candidatesTokenCount": 20, "thoughtsTokenCount": 30, "totalTokenCount": 1050}}
        status, out, row, _ = self._call(_Scripted(_sse(early, final)))
        self.assertEqual(status, 200)
        self.assertEqual(out["choices"][0]["message"]["content"], "attack")
        self.assertEqual((row["prompt_tokens"], row["completion_tokens"], row["cached_tokens"]), (1000, 50, 100))
        self.assertAlmostEqual(row["cost_usd"], (900 * 3 + 100 * 0.15 + 50 * 15) / 1e6)


class TestUrllibTransportOutcomes(unittest.TestCase):
    """The default transport tells "never sent" (free) from "lost after send" (charged)."""

    def test_refused_timeout_and_short_read(self) -> None:
        import socket
        import threading

        from srd2024.gateway.broker import LOST_AFTER_SEND, NOT_SENT, urllib_transport

        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]
        s.close()
        self.assertEqual(urllib_transport(f"http://127.0.0.1:{free_port}/x", {}, b"{}", 2)[0], NOT_SENT)

        def server(mode: str) -> int:
            srv = socket.socket()
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)

            def run() -> None:
                conn, _ = srv.accept()
                conn.recv(65536)
                if mode == "short":
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\ndata: {")
                    conn.close()
                else:
                    time.sleep(3)
                    conn.close()
                srv.close()

            threading.Thread(target=run, daemon=True).start()
            return srv.getsockname()[1]

        self.assertEqual(urllib_transport(f"http://127.0.0.1:{server('short')}/x", {}, b"{}", 5)[0], LOST_AFTER_SEND)
        self.assertEqual(urllib_transport(f"http://127.0.0.1:{server('slow')}/x", {}, b"{}", 1)[0], LOST_AFTER_SEND)


class TestSpriteExampleConfig(unittest.TestCase):
    def test_sprite_example_loads_holds_no_key_and_starts_at_the_2_usd_calibration_cap(self) -> None:
        from srd2024.gateway.config import load_config
        from tests.helpers import REPO_ROOT

        path = REPO_ROOT / "docs" / "gateway.sprite.example.json"
        cfg = load_config(path)
        self.assertEqual((cfg.provider.auth, cfg.provider.read_key()), ("none", None))
        self.assertEqual((cfg.caps.global_day_usd, cfg.caps.per_tester_day_usd), (2.0, 2.0))
        self.assertIsNone(cfg.client_ip_header, "set only after the H1 probe proves a header")
        self.assertNotIn("api_key", path.read_text())
        self.assertEqual(cfg.provider.api, "gemini", "the Google Gemini provider connector, native path (#856)")

    def test_gemini_config_rules(self) -> None:
        from tests.test_gateway import make_config as mk

        with self.assertRaises(ConfigError):
            mk(Path("/tmp/q"), provider={**NATIVE, "api": "anthropic"})
        with self.assertRaises(ConfigError):
            mk(Path("/tmp/q"), provider={**CONNECTOR, "gemini_stream": True})


class TestClientIpHeader(GatewayCase):
    config_over: dict[str, Any] = {"client_ip_header": "X-Sprite-Client-IP",
                                   "limits": {"invite_ip_per_hour": 2, "invite_global_per_hour": 1000,
                                              "tester_burst": 1000, "tester_rps": 1000}}

    def _hit(self, headers: dict[str, str]) -> int:
        return self.req("GET", "/i/" + "A" * 22, headers=headers)[0]

    def test_buckets_follow_the_configured_header_only(self) -> None:
        a = {"X-Sprite-Client-IP": "203.0.113.7"}
        self.assertEqual([self._hit(a) for _ in range(3)], [404, 404, 429])
        self.assertEqual(self._hit({"X-Sprite-Client-IP": "198.51.100.9"}), 404, "another client, own bucket")

    def test_x_forwarded_for_is_never_read(self) -> None:
        statuses = [self._hit({"X-Sprite-Client-IP": "203.0.113.50", "X-Forwarded-For": f"10.0.0.{i}"})
                    for i in range(3)]
        self.assertEqual(statuses, [404, 404, 429], "rotating XFF doesn't buy new buckets")

    def test_missing_duplicate_or_malformed_values_share_the_unknown_bucket(self) -> None:
        spoofs = [{}, {"X-Sprite-Client-IP": "not-an-ip"}, {"X-Sprite-Client-IP": "203.0.113.1, 198.51.100.2"}]
        self.assertEqual([self._hit(h) for h in spoofs], [404, 404, 429])
        conn_headers = [("X-Sprite-Client-IP", "192.0.2.1"), ("X-Sprite-Client-IP", "192.0.2.2")]
        import http.client

        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest("GET", "/i/" + "A" * 22)
        for k, v in conn_headers:
            c.putheader(k, v)
        c.endheaders()
        self.assertEqual(c.getresponse().status, 429, "a duplicated header is 'unknown' too")
        c.close()

    def test_forgeable_chains_are_refused_as_config(self) -> None:
        for bad in ("X-Forwarded-For", "x-forwarded-for", "Forwarded", "X-Forwarded-Host", "True-Client-IP",
                    "Bad Header", ""):
            with self.subTest(header=bad), self.assertRaises(ConfigError):
                make_config(Path(self.tmp.name) / "y", client_ip_header=bad)


class TestPeerIpWhenUnconfigured(GatewayCase):
    config_over: dict[str, Any] = {"limits": {"invite_ip_per_hour": 2, "invite_global_per_hour": 1000,
                                              "tester_burst": 1000, "tester_rps": 1000}}

    def test_headers_are_ignored_without_client_ip_header(self) -> None:
        statuses = [self.req("GET", "/i/" + "A" * 22, headers={"X-Sprite-Client-IP": f"203.0.113.{i}",
                                                              "Fly-Client-IP": f"198.51.100.{i}"})[0]
                    for i in range(3)]
        self.assertEqual(statuses, [404, 404, 429], "all from the same TCP peer")


class TestGlobalInviteLimiter(GatewayCase):
    config_over: dict[str, Any] = {"client_ip_header": "X-Sprite-Client-IP",
                                   "limits": {"invite_ip_per_hour": 100, "invite_global_per_hour": 3,
                                              "tester_burst": 1000, "tester_rps": 1000}}

    def test_global_limit_holds_across_ips_and_restarts(self) -> None:
        hits = [self.req("GET", "/i/" + "A" * 22, headers={"X-Sprite-Client-IP": f"203.0.113.{i}"})[0]
                for i in range(4)]
        self.assertEqual(hits, [404, 404, 404, 429])
        self.gw.shutdown()
        self.gw = Gateway(self.config, transport=self.provider, api_key="unused-key-for-tests", clock=self.clock)
        self.gw.start()
        self.port = self.gw.public_server.server_address[1]
        self.assertEqual(self.req("GET", "/i/" + "A" * 22, headers={"X-Sprite-Client-IP": "198.51.100.1"})[0], 429,
                         "persisted in SQLite")
        rows = self.gw.store.q("SELECT * FROM invite_attempts")
        self.assertEqual(set(rows[0].keys()), {"ts"}, "no IPs stored")
        self.clock.t += 3601
        self.assertEqual(self.req("GET", "/i/" + "A" * 22, headers={"X-Sprite-Client-IP": "198.51.100.1"})[0], 404)


class TestRetentionPurge(GatewayCase):
    config_over: dict[str, Any] = {"retention": {"playtest_end": "2026-12-15"}}

    def _seed(self) -> tuple[str, Path]:
        cookie = self.join("alice")
        self.ai_run(cookie)
        self.feedback(cookie)
        tid = self.tid_of("alice")
        traces = list((self.config.data_dir / "testers" / tid / "traces").glob("*.json"))
        self.assertTrue(traces)
        return tid, traces[0]

    def test_traces_and_feedback_go_30_days_after_the_playtest_and_old_audit_lines_after_90(self) -> None:
        import datetime as dt

        tid, trace = self._seed()
        audit = self.config.data_dir / "audit.jsonl"
        old = json.dumps({"ts": int(self.clock.t) - 91 * 86400, "event": "ancient"})
        audit.write_text(old + "\n" + audit.read_text())
        end = dt.datetime(2026, 12, 15, tzinfo=dt.timezone.utc).timestamp()

        self.clock.t = end + 86400 + 29 * 86400  # inside the window: traces and feedback stay
        r = purge(self.config, self.gw.store, self.gw.audit)
        self.assertFalse(r["playtest_purge_due"])
        self.assertTrue(trace.exists())
        self.assertEqual(r["audit_lines"], 1)
        self.assertNotIn("ancient", audit.read_text())

        self.clock.t = end + 86400 + 30 * 86400
        dry = purge(self.config, self.gw.store, self.gw.audit, dry_run=True)
        self.assertEqual((dry["traces"], dry["feedback"]), (1, 1))
        self.assertTrue(trace.exists(), "dry run changes nothing")
        done = purge(self.config, self.gw.store, self.gw.audit)
        self.assertEqual((done["traces"], done["feedback"]), (1, 1))
        self.assertFalse(trace.exists())
        self.assertEqual(self.gw.store.one("SELECT COUNT(*) AS n FROM feedback")["n"], 0)
        self.assertIsNone(self.gw.store.one("SELECT 1 FROM runs WHERE question_json IS NOT NULL"))
        self.assertGreater(self.gw.store.one("SELECT COUNT(*) AS n FROM calls")["n"], 0, "costs stay")
        self.assertNotIn(GOOD_TEXT[:30], audit.read_text())
        self.assertEqual(os.stat(audit).st_mode & 0o777, 0o600)
        self.assertIn('"event": "purge"', audit.read_text())

    def test_no_playtest_end_means_no_playtest_purge(self) -> None:
        self.gw.shutdown()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = make_config(Path(tmp.name) / "gw")
        gw = Gateway(cfg, transport=FakeProvider(), api_key="unused-key-for-tests", clock=self.clock)
        self.addCleanup(gw.store.close)
        self.assertFalse(purge(cfg, gw.store, gw.audit)["playtest_purge_due"])

    def test_bad_retention_config(self) -> None:
        for bad in ({"playtest_end": "15/12/2026"}, {"audit_days": 0}, "x"):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                make_config(Path(self.tmp.name) / "z", retention=bad)


if __name__ == "__main__":
    unittest.main()
