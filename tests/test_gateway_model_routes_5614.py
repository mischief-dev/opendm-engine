"""opendm CoS 5614: the broker's one-model pin becomes a short allowlist of models.

Each allowlisted model has its price, thinking ceiling and max_tokens clamp fixed in the gateway config. A request
may name an allowlisted model and ask for thinking at or below that model's ceiling; any other name (or none) runs on
the primary model, as before. The ledger records the model that ran, priced at that model's rates. Caps unchanged.
"""

from __future__ import annotations

import secrets
import tempfile
import unittest
from pathlib import Path
from typing import Any

from srd2024.gateway.broker import Broker
from srd2024.gateway.config import ConfigError, config_from_dict
from srd2024.gateway.store import AuditLog, Store
from tests.test_gateway import Clock
from tests.test_gateway_dm_f8 import FakeGeminiTransport, FakeOpenAITransport, chat_body, make_dm_config

LITE = "gemini-3.5-flash-lite"
LITE_ROUTE = {"model": LITE, "thinking_level": "minimal", "max_tokens": 2048,
              "pricing": {"input_per_mtok": 0.10, "output_per_mtok": 0.40, "cached_input_per_mtok": 0.01}}


def raw_config(data_dir: Path, **provider_over: Any) -> dict[str, Any]:
    cfg = make_dm_config(data_dir, thinking_level="low", max_tokens=1024)
    raw = {
        "public_origin": "https://playtest.example.test",
        "data_dir": str(data_dir),
        "dm_enabled": True,
        "srd_web_cmd": ["python3", "-m", "srd2024.web"],
        "provider": {
            "base_url": cfg.provider.base_url, "model": "gemini-4-neon", "api": "gemini",
            "api_key_env": "GATEWAY_5614_TEST_KEY_UNUSED", "max_tokens": 1024, "thinking_level": "low",
            "pricing": {"input_per_mtok": 3.0, "output_per_mtok": 15.0, "cached_input_per_mtok": 0.15},
            "models": [dict(LITE_ROUTE)],
            **provider_over,
        },
        "caps": {"per_run_usd": 1.0, "per_tester_day_usd": 2.0, "global_day_usd": 25.0},
    }
    return raw


class TestConfig(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp()) / "gw"

    def test_models_parse_with_their_own_price_ceiling_and_clamp(self) -> None:
        p = config_from_dict(raw_config(self.dir)).provider
        r = p.route(LITE)
        self.assertEqual((r.model, r.thinking_level, r.max_tokens), (LITE, "minimal", 2048))
        self.assertEqual(r.pricing.output_per_mtok, 0.40)
        self.assertEqual(p.route("gemini-4-neon"), p.primary)
        self.assertEqual(p.route("not-listed"), p.primary, "an unlisted name never picks a model")
        self.assertEqual(p.route(None), p.primary)

    def test_no_models_is_the_old_single_pin(self) -> None:
        p = config_from_dict(raw_config(self.dir, models=[])).provider
        self.assertEqual(p.models, ())
        self.assertEqual(p.route(LITE).model, "gemini-4-neon")

    def test_bad_models_are_refused(self) -> None:
        bad: list[Any] = [
            "x",
            [{**LITE_ROUTE, "model": "gemini-4-neon"}],  # the primary again
            [LITE_ROUTE, LITE_ROUTE],  # a repeat
            [{**LITE_ROUTE, "thinking_level": "max"}],
            [{**LITE_ROUTE, "tools": []}],  # unknown key
            [{k: v for k, v in LITE_ROUTE.items() if k != "pricing"}],
            [{**LITE_ROUTE, "model": "two words"}],
            [dict(LITE_ROUTE, model=f"m{i}") for i in range(9)],
        ]
        for models in bad:
            with self.subTest(models=str(models)[:60]):
                with self.assertRaises(ConfigError):
                    config_from_dict(raw_config(self.dir, models=models))


class _Harness(unittest.TestCase):
    def make(self, *, api: str = "gemini", caps: dict[str, float] | None = None, dm_tools: bool = False,
             ) -> tuple[Broker, Store, str, Any]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data_dir = Path(tmp.name) / "gw"
        raw = raw_config(data_dir, api=api)
        if api == "openai":
            raw["provider"]["base_url"] = "https://provider.example.test/v1"
        if caps:
            raw["caps"] = caps
        raw["dm_tools"] = dm_tools
        cfg = config_from_dict(raw)
        clock = Clock()
        store = Store(data_dir / "gateway.sqlite3", clock=clock)
        self.addCleanup(store.close)
        audit = AuditLog(data_dir / "audit.jsonl", clock=clock)
        keys: dict[str, str] = {}
        tx = FakeGeminiTransport() if api == "gemini" else FakeOpenAITransport()
        broker = Broker(cfg, store, audit, tester_for_child_key=lambda k: keys.get(k), killed=lambda: False,
                        self_url=lambda: "http://127.0.0.1:19999/broker", transport=tx, api_key="k_" + "x" * 30)
        host = store.create_tester("h5614", start_tokens=0, token_ttl_days=7)
        key = "ck_" + secrets.token_urlsafe(24)
        keys[key] = host
        _, run = broker.issue_run(key, {"kind": "dm", "game_id": "g5614"})
        self.child_key, self.run_id, self.keys = key, run["run_id"], keys
        return broker, store, run["run_bearer"], tx

    @staticmethod
    def ledger(store: Store) -> list[dict[str, Any]]:
        return [dict(r) for r in store._db.execute(  # noqa: SLF001 - the test reads the ledger as ops would
            "SELECT model, prompt_tokens, completion_tokens, cost_usd FROM calls ORDER BY id")]


class TestChatRoutes(_Harness):
    def test_a_named_model_runs_at_its_own_thinking_clamp_and_price(self) -> None:
        broker, store, bearer, tx = self.make()
        st, out = broker.chat(bearer, chat_body(model=LITE, thinking_level="minimal", max_tokens=4096))
        self.assertEqual(st, 200, out)
        url, _, body = tx.calls[-1]
        self.assertIn(f"/models/{LITE}:generateContent", url)
        self.assertEqual(body["generationConfig"]["thinkingConfig"], {"thinkingLevel": "minimal"})
        self.assertEqual(body["generationConfig"]["maxOutputTokens"], 2048, "the model's own clamp")
        self.assertEqual(out["model"], LITE)
        row = self.ledger(store)[-1]
        self.assertEqual(row["model"], LITE)
        self.assertAlmostEqual(row["cost_usd"], (500 * 0.10 + 100 * 0.40) / 1e6, "flash-lite's price, not Neon's")

    def test_more_thinking_than_the_ceiling_is_lowered_and_less_is_kept(self) -> None:
        broker, _, bearer, tx = self.make()
        broker.chat(bearer, chat_body(model=LITE, thinking_level="high"))
        self.assertEqual(tx.calls[-1][2]["generationConfig"]["thinkingConfig"], {"thinkingLevel": "minimal"})
        broker.chat(bearer, chat_body(thinking_level="minimal"))  # the primary, below its "low" ceiling
        self.assertIn("/models/gemini-4-neon:", tx.calls[-1][0])
        self.assertEqual(tx.calls[-1][2]["generationConfig"]["thinkingConfig"], {"thinkingLevel": "minimal"})
        broker.chat(bearer, chat_body(thinking_level="none"))
        self.assertNotIn("thinkingConfig", tx.calls[-1][2]["generationConfig"])
        broker.chat(bearer, chat_body())  # nothing asked: the ceiling, as before
        self.assertEqual(tx.calls[-1][2]["generationConfig"]["thinkingConfig"], {"thinkingLevel": "low"})

    def test_an_unlisted_model_runs_on_the_primary_and_the_ledger_says_so(self) -> None:
        broker, store, bearer, tx = self.make()
        st, out = broker.chat(bearer, chat_body(model="gemini-9-ultra", thinking_level="high"))
        self.assertEqual(st, 200)
        self.assertIn("/models/gemini-4-neon:", tx.calls[-1][0])
        self.assertEqual(tx.calls[-1][2]["generationConfig"]["thinkingConfig"], {"thinkingLevel": "low"})
        self.assertEqual(self.ledger(store)[-1]["model"], "gemini-4-neon")
        self.assertAlmostEqual(self.ledger(store)[-1]["cost_usd"], (500 * 3.0 + 100 * 15.0) / 1e6)

    def test_a_bad_thinking_level_is_refused_before_any_call(self) -> None:
        broker, _, bearer, tx = self.make()
        for bad in ("max", "LOW", 1, True, [], {}):
            with self.subTest(bad=bad):
                st, out = broker.chat(bearer, chat_body(model=LITE, thinking_level=bad))
                self.assertEqual(st, 400)
                self.assertIn("thinking_level", out["error"])
        self.assertEqual(tx.calls, [])

    def test_openai_wire_names_the_model_and_effort(self) -> None:
        broker, store, bearer, tx = self.make(api="openai")
        st, _ = broker.chat(bearer, chat_body(model=LITE, thinking_level="low"))
        self.assertEqual(st, 200)
        body = tx.calls[-1][2]
        self.assertEqual((body["model"], body["reasoning_effort"], body["max_tokens"]), (LITE, "minimal", 2048))
        self.assertEqual(self.ledger(store)[-1]["model"], LITE)

    def test_the_reservation_is_priced_at_the_named_model(self) -> None:
        # One Neon call reserves ~$0.023 (1,024 + 2,048 thinking output at $15/M); a 1-cent run cap refuses it.
        # flash-lite reserves a tiny fraction of that, so the same cap lets it through.
        broker, _, bearer, tx = self.make(caps={"per_run_usd": 0.01, "per_tester_day_usd": 2.0,
                                                "global_day_usd": 25.0})
        st, out = broker.chat(bearer, chat_body())
        self.assertEqual((st, out.get("reason")), (402, "cap_reached"))
        self.assertEqual(tx.calls, [])


class TestReservationOnAFreshRun(_Harness):
    def test_lite_fits_under_a_cap_neon_does_not(self) -> None:
        broker, _, bearer, tx = self.make(caps={"per_run_usd": 0.01, "per_tester_day_usd": 2.0,
                                                "global_day_usd": 25.0})
        st, out = broker.chat(bearer, chat_body(model=LITE))
        self.assertEqual(st, 200, out)
        self.assertIn(f"/models/{LITE}:", tx.calls[-1][0])


class TestNativeRoutes(_Harness):
    def test_the_masters_native_turn_may_name_a_model_too(self) -> None:
        broker, store, bearer, tx = self.make(dm_tools=True)
        body = {"contents": [{"role": "user", "parts": [{"text": "Look around."}]}],
                "model": LITE, "thinking_level": "minimal"}
        st, out = broker.generate(bearer, body)
        self.assertEqual(st, 200, out)
        self.assertIn(f"/models/{LITE}:generateContent", tx.calls[-1][0])
        self.assertEqual(tx.calls[-1][2]["generationConfig"]["thinkingConfig"], {"thinkingLevel": "minimal"})
        self.assertEqual(out["modelVersion"], LITE)
        self.assertEqual(self.ledger(store)[-1]["model"], LITE)

    def test_native_without_a_model_is_the_primary_as_before(self) -> None:
        broker, _, bearer, tx = self.make(dm_tools=True)
        st, out = broker.generate(bearer, {"contents": [{"role": "user", "parts": [{"text": "Hi."}]}]})
        self.assertEqual(st, 200, out)
        self.assertIn("/models/gemini-4-neon:generateContent", tx.calls[-1][0])
        self.assertEqual(tx.calls[-1][2]["generationConfig"]["thinkingConfig"], {"thinkingLevel": "low"})


class TestRunCalls(_Harness):
    """The run's billed calls, for the child's own record (abandoned ones included)."""

    def test_every_billed_call_after_an_id_with_model_tokens_and_cost(self) -> None:
        broker, store, bearer, _ = self.make()
        broker.chat(bearer, chat_body(model=LITE))
        broker.chat(bearer, chat_body())
        st, out = broker.run_calls(self.child_key, self.run_id, {})
        self.assertEqual(st, 200, out)
        calls = out["calls"]
        self.assertEqual([c["model"] for c in calls], [LITE, "gemini-4-neon"])
        self.assertEqual(set(calls[0]), {"id", "ts", "model", "call_kind", "status", "prompt_tokens",
                                         "cached_tokens", "completion_tokens", "cost_usd"})
        self.assertAlmostEqual(sum(c["cost_usd"] for c in calls), float(store.run(self.run_id)["cost_usd"]))
        st, out = broker.run_calls(self.child_key, self.run_id, {"after": calls[0]["id"]})
        self.assertEqual([c["model"] for c in out["calls"]], ["gemini-4-neon"])

    def test_only_the_runs_own_child_sees_them(self) -> None:
        broker, store, bearer, _ = self.make()
        broker.chat(bearer, chat_body())
        other = store.create_tester("other5614", start_tokens=0, token_ttl_days=7)
        other_key = "ck_" + secrets.token_urlsafe(24)
        self.keys[other_key] = other
        self.assertEqual(broker.run_calls(other_key, self.run_id, {})[0], 404)
        self.assertEqual(broker.run_calls(None, self.run_id, {})[0], 401)
        self.assertEqual(broker.run_calls("ck_unknown", self.run_id, {})[0], 401)
        self.assertEqual(broker.run_calls(self.child_key, "r_nope", {})[0], 404)
        for bad in (-1, "3", True, 1.5):
            self.assertEqual(broker.run_calls(self.child_key, self.run_id, {"after": bad})[0], 400)


class TestOldLedgerGetsTheModelColumn(unittest.TestCase):
    def test_an_existing_calls_table_is_migrated(self) -> None:
        import sqlite3
        d = Path(tempfile.mkdtemp())
        db = sqlite3.connect(d / "gateway.sqlite3")
        db.execute("CREATE TABLE calls (id INTEGER PRIMARY KEY, run_id TEXT, tester_id TEXT, ts INTEGER, "
                   "prompt_tokens INTEGER, completion_tokens INTEGER, cost_usd REAL, status INTEGER)")
        db.commit()
        db.close()
        store = Store(d / "gateway.sqlite3", clock=Clock())
        self.addCleanup(store.close)
        cols = {str(r[1]) for r in store._db.execute("PRAGMA table_info(calls)")}  # noqa: SLF001
        self.assertIn("model", cols)


if __name__ == "__main__":
    unittest.main()
