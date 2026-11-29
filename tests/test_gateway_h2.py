"""#190 (hosting H2, Sprite rev 2): broker auth "none", client_ip_header, a persisted global /i/ limiter, and the
retention purge. Fake provider only."""

from __future__ import annotations

import json
import os
import tempfile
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
