"""An LLM `--enemy-agent` under `--budget-usd` is priced, reserved and metered like a paid contender.

Before this, only contenders were priced. `--enemy-agent anthropic:...` or `openai:...` ran unpriced and unmetered under
a cap, the same $0-recorded leak #100 fixed for contenders. These tests use fake transports and make no live calls.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from srd2024.arena import run_benchmark
from srd2024.arena.agents import ProviderUnavailable
from srd2024.arena.budget import BudgetLedger
from srd2024.engine.store import RulesStore

_END = json.dumps({"intent": {"type": "end_turn", "actor_id": "ACTOR"}, "rationale": "r", "table_talk": None})


class _Transport:
    def __init__(self, *, fail_after: int | None = None, fail: Exception | None = None) -> None:
        self.calls = 0
        self.fail_after, self.fail = fail_after, fail

    def __call__(self, url, headers, payload, timeout):
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise self.fail
        user = payload["messages"][-1]["content"]
        actor = json.loads(user.split("OBSERVATION:\n", 1)[1].split("\n\nRespond", 1)[0])["self"]["id"]
        return {"choices": [{"message": {"content": _END.replace("ACTOR", actor)}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 100}}


def _llm(model: str = "gpt-6.2-astra", **kw: Any) -> dict[str, Any]:
    return {"driver": f"openai:{model}", "api_key": "k", "http_transport": _Transport(**kw)}


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()[1:]]


class TestEnemyAgentMetering(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def _ledger(self, tmp: str, cap: float = 150.0, **kw: Any) -> BudgetLedger:
        return BudgetLedger.init(cap, Path(tmp) / "ledger.jsonl", **kw)

    def test_unpriced_llm_enemy_is_refused_up_front(self) -> None:
        for enemy in ("anthropic:claude-opus-5-5", "xai:grok-9", "openai-compat:some-model"):
            with self.subTest(enemy=enemy), tempfile.TemporaryDirectory() as tmp:
                led = self._ledger(tmp)
                with self.assertRaises(ValueError) as cm:
                    run_benchmark(scenarios=["goblin-ambush"], contenders=["heuristic-tactical"], enemy_agent=enemy,
                                  seeds=[1], rules=self.rules, budget=led)
                self.assertIn("enemy agent", str(cm.exception))
                self.assertEqual(_rows(led.path), [], "nothing reserved")

    def test_priced_enemy_without_a_limit_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            led = self._ledger(tmp, price_overrides={"some-model": (1.0, 2.0)})
            with self.assertRaises(ValueError) as cm:
                run_benchmark(scenarios=["goblin-ambush"], contenders=["heuristic-tactical"],
                              enemy_agent="openai-compat:some-model", seeds=[1], rules=self.rules, budget=led)
            self.assertIn("per-match limit", str(cm.exception))

    def test_subscription_and_offline_enemies_need_no_reservation(self) -> None:
        for enemy in ("claude-code:claude-opus-5-5", "heuristic-tactical"):
            with self.subTest(enemy=enemy), tempfile.TemporaryDirectory() as tmp:
                led = self._ledger(tmp)
                rep = run_benchmark(scenarios=["goblin-ambush"], contenders=["random"], enemy_agent=enemy,
                                    seeds=[] if enemy.startswith("claude-code") else [1], rules=self.rules, budget=led)
                self.assertNotIn("enemy_match_limit_usd", rep["budget"])
                self.assertEqual(_rows(led.path), [])

    def test_paid_enemy_vs_offline_contender_is_reserved_and_metered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            led = self._ledger(tmp)
            rep = run_benchmark(scenarios=["goblin-ambush"], contenders=["heuristic-tactical"], enemy_agent=_llm(),
                                seeds=[1, 2], rules=self.rules, budget=led)
            rows = _rows(led.path)
            reserves = [r for r in rows if r["type"] == "reserve"]
            settles = [r for r in rows if r["type"] == "settle"]
            self.assertEqual([r["amount_usd"] for r in reserves], [15.0, 15.0])  # astra's per-match limit
            self.assertTrue(all(r["enemy_agent"] == "openai:gpt-6.2-astra" for r in reserves))
            self.assertTrue(all(r["outcome"] == "finished" and r["enemy_calls"] > 0 for r in settles))
            costs = [m["cost_usd"] for m in rep["matches"]]
            self.assertTrue(all(c > 0 for c in costs))
            self.assertEqual(costs, [m["enemy_cost_usd"] for m in rep["matches"]])
            self.assertAlmostEqual(led.spent(), sum(costs), places=5)
            self.assertEqual(led.committed(), led.spent(), "no reservation left open")
            self.assertEqual(rep["budget"]["enemy_match_limit_usd"], 15.0)

    def test_paid_contender_and_paid_enemy_share_one_reservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            led = self._ledger(tmp)
            rep = run_benchmark(scenarios=["goblin-ambush"], contenders=[_llm("grok-4.7")], enemy_agent=_llm(),
                                seeds=[1], rules=self.rules, budget=led)
            reserves = [r for r in _rows(led.path) if r["type"] == "reserve"]
            self.assertEqual([r["amount_usd"] for r in reserves], [8.0 + 15.0])
            m = rep["matches"][0]
            self.assertGreater(m["cost_usd"], m["enemy_cost_usd"])
            self.assertAlmostEqual(led.spent(), m["cost_usd"], places=5)

    def test_enemy_cost_counts_toward_the_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            led = self._ledger(tmp, cap=20.0)  # room for one $15 enemy reservation, not two at once
            rep = run_benchmark(scenarios=["goblin-ambush"], contenders=["heuristic-tactical"], enemy_agent=_llm(),
                                seeds=[1, 2, 3], rules=self.rules, budget=led)
            self.assertEqual(len(rep["matches"]), 3, "each match settles before the next reserves")
            led2 = BudgetLedger.init(20.0, Path(tmp) / "spent.jsonl")
            rid = led2.reserve({"contender": "earlier"}, 10.0)
            led2.settle(rid, 10.0, {"contender": "earlier"})  # $10 left; the enemy needs $15
            rep2 = run_benchmark(scenarios=["goblin-ambush"], contenders=["heuristic-tactical"], enemy_agent=_llm(),
                                 seeds=[1], rules=self.rules, budget=led2)
            self.assertEqual(rep2["matches"], [])
            self.assertEqual([a["reason"] for a in rep2["aborted_contenders"]], ["budget_cap"])

    def test_enemy_out_of_credits_stops_every_remaining_contender(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            led = self._ledger(tmp)
            enemy = _llm(fail_after=8, fail=ProviderUnavailable("out_of_credits", "no credits (HTTP 402)."))
            rep = run_benchmark(scenarios=["goblin-ambush"], contenders=["heuristic-tactical", "random"],
                                enemy_agent=enemy, seeds=[1, 2, 3, 4], rules=self.rules, budget=led)
            reasons = [(a["label"], a["reason"]) for a in rep["aborted_contenders"]]
            self.assertEqual(reasons, [("heuristic-tactical", "enemy_out_of_credits"),
                                       ("random", "enemy_out_of_credits")])
            self.assertTrue(all("enemy agent openai:gpt-6.2-astra" in a["message"] for a in rep["aborted_contenders"]))
            self.assertEqual(rep["aborted_contenders"][1]["matches_completed"], 0)
            settles = [r for r in _rows(led.path) if r["type"] == "settle"]
            self.assertEqual(settles[-1]["outcome"], "aborted:enemy_out_of_credits")
            self.assertEqual(led.committed(), led.spent(), "the aborted match settled too")

    def test_party_side_stop_is_not_blamed_on_the_enemy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            led = self._ledger(tmp)
            party = _llm("grok-4.7", fail_after=3, fail=ProviderUnavailable("out_of_credits", "no credits."))
            rep = run_benchmark(scenarios=["goblin-ambush"], contenders=[party, "heuristic-tactical"],
                                enemy_agent=_llm(), seeds=[1, 2], rules=self.rules, budget=led)
            self.assertEqual([(a["label"], a["reason"]) for a in rep["aborted_contenders"]],
                             [("openai:grok-4.7", "out_of_credits")])
            self.assertEqual(len([m for m in rep["matches"] if m["contender"] == "heuristic-tactical"]), 2)

    def test_without_a_budget_nothing_changes(self) -> None:
        rep = run_benchmark(scenarios=["goblin-ambush"], contenders=["heuristic-tactical"], enemy_agent=_llm(),
                            seeds=[1], rules=self.rules)
        self.assertNotIn("cost_usd", rep["matches"][0])
        self.assertNotIn("budget", rep)


if __name__ == "__main__":
    unittest.main()
