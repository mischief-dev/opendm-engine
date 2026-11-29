"""#191: `srd-gateway calibrate` runs LLM-seat matches through the broker's own accounting. Fake provider only."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from srd2024.gateway.calibrate import calibrate
from srd2024.gateway.server import Gateway
from tests.test_gateway import API_KEY, Clock, FakeProvider, make_config


class TestCalibrate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.provider = FakeProvider(usage={"prompt_tokens": 1200, "completion_tokens": 150, "total_tokens": 1500,
                                            "prompt_tokens_details": {"cached_tokens": 1000}})

    def _gateway(self, **over) -> Gateway:
        gw = Gateway(make_config(Path(self.tmp.name) / "gw", **over), transport=self.provider, api_key=API_KEY,
                     clock=Clock())
        gw.start()
        self.addCleanup(gw.shutdown)
        return gw

    def test_three_runs_report_the_brokers_own_accounting(self) -> None:
        gw = self._gateway(caps={"per_run_usd": 5.0, "per_tester_day_usd": 10.0, "global_day_usd": 25.0})
        report = calibrate(gw, runs=3, scenario="goblin-ambush", seed=1)
        self.assertEqual(report["summary"]["completed_runs"], 3, json.dumps(report, indent=1)[:2000])
        self.assertEqual(report["model"], "gemini-4-neon")
        for run in report["runs"]:
            self.assertGreater(run["calls"], 0)
            rows = gw.store.q("SELECT * FROM calls WHERE run_id=?", (run["run_id"],))
            self.assertEqual(run["calls"], len(rows))
            self.assertAlmostEqual(run["cost_usd"], sum(float(r["cost_usd"]) for r in rows), places=6)
            # 200 uncached input at $3 + 1000 cached at $0.15 + 300 output (total - prompt) at $15, per call
            per_call = (200 * 3 + 1000 * 0.15 + 300 * 15) / 1e6
            self.assertAlmostEqual(run["cost_usd"], round(per_call * run["calls"], 6), places=6)
            self.assertEqual(run["cached_tokens"], 1000 * run["calls"])
        self.assertAlmostEqual(report["summary"]["total_cost_usd"], sum(r["cost_usd"] for r in report["runs"]),
                               places=5)
        self.assertEqual(gw.store.tester_count(), 0, "throwaway testers are revoked; no tester slot used")
        self.assertIsNone(gw.store.one("SELECT 1 FROM runs WHERE feedback_state='owed'"))
        body = self.provider.calls[0][2]
        self.assertEqual(body["model"], "gemini-4-neon", "the calls went through the broker (model pinned)")
        events = [json.loads(x)["event"] for x in (gw.config.data_dir / "audit.jsonl").read_text().splitlines()]
        self.assertIn("calibrate_start", events)
        self.assertIn("model_call", events)

    def test_spend_counts_toward_the_caps_and_a_spent_global_cap_refuses(self) -> None:
        gw = self._gateway(caps={"per_run_usd": 0.5, "per_tester_day_usd": 2.0, "global_day_usd": 2.0})
        tid = gw.store.create_tester("someone", start_tokens=1, token_ttl_days=1)
        run_id, _ = gw.store.create_run(tid, "encounter", 3600, "x")
        gw.store.record_call(run_id, tid, 0, 0, 1.999, 200)
        report = calibrate(gw, runs=2, scenario="goblin-ambush")
        self.assertEqual(report["summary"]["completed_runs"], 0)
        self.assertIn("cap_reached", report["runs"][0]["error"])

    def test_the_throwaway_tester_is_revoked_even_when_the_audit_write_fails(self) -> None:
        """#195 MF3."""
        from unittest import mock

        gw = self._gateway()
        real = gw.audit.write

        def failing(event: str, **fields):
            if event == "calibrate_start":
                raise OSError("disk full")
            return real(event, **fields)

        with mock.patch.object(gw.audit, "write", failing), self.assertRaises(OSError):
            calibrate(gw, runs=1)
        rows = gw.store.q("SELECT revoked_at FROM testers WHERE handle LIKE 'calibrate-%'")
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0]["revoked_at"], "revoked despite the failure")
        self.assertEqual(gw.store.tester_count(), 0)

    def test_native_gemini_path(self) -> None:
        """#190: calibrate through the native Gemini transport (generateContent and the stream)."""
        from tests.test_gateway_h2 import NATIVE, FakeGemini

        for stream in (False, True):
            with self.subTest(stream=stream):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                fake = FakeGemini(stream=stream)
                gw = Gateway(make_config(Path(tmp.name) / "gw", provider={**NATIVE, "gemini_stream": stream},
                                         caps={"per_run_usd": 5.0, "per_tester_day_usd": 10.0, "global_day_usd": 25.0}),
                             transport=fake, clock=Clock())
                gw.start()
                self.addCleanup(gw.shutdown)
                report = calibrate(gw, runs=1, scenario="goblin-ambush")
                self.assertEqual(report["summary"]["completed_runs"], 1)
                run = report["runs"][0]
                self.assertGreater(run["calls"], 0)
                self.assertEqual(run["output_tokens"], 200 * run["calls"], "thoughts billed as output")
                self.assertEqual(run["cached_tokens"], 600 * run["calls"])
                self.assertIn(":streamGenerateContent" if stream else ":generateContent", fake.calls[0][0])
                self.assertIn("gemini", report["provider_api"])

    def test_runs_are_bounded(self) -> None:
        gw = self._gateway()
        for bad in (0, 11):
            with self.subTest(runs=bad), self.assertRaises(ValueError):
                calibrate(gw, runs=bad)


if __name__ == "__main__":
    unittest.main()
