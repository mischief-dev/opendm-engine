"""#181: the hosted-playtest feedback helpers that the gateway imports (decision question and payload validation).

They're pure and deterministic, and they treat the trace as hostile, since a compromised child could write
anything into it.
"""

from __future__ import annotations

import json
import unittest
from typing import Any

from srd2024.arena import HeuristicTacticalDriver, run_match
from srd2024.arena import dungeon as dungeon_mod
from srd2024.arena.playtest_feedback import pick_decision_question, validate_feedback
from srd2024.arena.scenarios import load_scenario
from srd2024.engine.store import RulesStore

RID = "r_" + "A" * 22
RID2 = "r_" + "Z" * 22


def _good(question: dict[str, Any] | None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "run_id": RID,
        "ratings": {"fun": 4, "clarity": 3, "ai_quality": 5},
        "text": "The goblins flanked well and the wizard's spell choice made sense, but the map was hard to read at first.",
    }
    if question is not None:
        payload["answer"] = {"question_id": question["id"], "text": "Yes, it focused the wounded goblin first."}
    return payload


class TestDecisionQuestion(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        r = RulesStore()
        cls.match = run_match(load_scenario("goblin-ambush", r), rules=r, seed=3, party_driver=HeuristicTacticalDriver(r),
                              enemy_driver=HeuristicTacticalDriver(r))
        cls.dungeon = dungeon_mod.run_dungeon("ashfall-keep", rules=r, seed=3, party_driver=HeuristicTacticalDriver(r),
                                              enemy_driver=HeuristicTacticalDriver(r))

    def test_question_is_anchored_to_a_real_decision(self) -> None:
        for trace in (self.match, self.dungeon):
            q = pick_decision_question(trace, RID)
            assert q is not None
            ref = q["decision_ref"]
            acts = trace["actions"] if ref["room"] is None else trace["rooms"][ref["room"]]["actions"]
            hit = [a for a in acts if a["seq"] == ref["seq"] and a["actor_id"] == ref["actor_id"]]
            self.assertEqual(len(hit), 1)
            self.assertNotEqual(hit[0]["intent"]["type"], "end_turn")
            self.assertIn(hit[0]["actor_name"], q["text"])
            self.assertIn(f"Round {ref['round']}", q["text"])
            self.assertRegex(q["id"], r"^q_[0-9a-f]{16}$")

    def test_deterministic_by_run_id_and_survives_json(self) -> None:
        a = pick_decision_question(self.dungeon, RID)
        self.assertEqual(a, pick_decision_question(json.loads(json.dumps(self.dungeon)), RID))
        others = {json.dumps(pick_decision_question(self.dungeon, "r_" + c * 22)) for c in "ABCDEFGH"}
        self.assertGreater(len(others), 1, "different runs get different decisions")

    def test_llm_seat_decisions_come_first(self) -> None:
        trace = json.loads(json.dumps(self.match))
        llm_actor = next(a for a in trace["actions"] if a["intent"]["type"] == "attack")
        llm_actor["driver"] = "openai-compat:some-model"
        for c in "ABCDEFGH":
            q = pick_decision_question(trace, "r_" + c * 22)
            assert q is not None
            self.assertEqual(q["decision_ref"]["seq"], llm_actor["seq"])

    def test_no_question_without_a_decision_or_a_valid_run_id(self) -> None:
        self.assertIsNone(pick_decision_question(self.match, "r_short"))
        self.assertIsNone(pick_decision_question(self.match, None))  # type: ignore[arg-type]
        ends = {"actions": [{"seq": 1, "round": 1, "actor_id": "a", "actor_name": "A", "intent": {"type": "end_turn"}}]}
        self.assertIsNone(pick_decision_question(ends, RID))

    def test_hostile_traces_are_contained(self) -> None:
        for bad in (None, [], "x", 5, {"actions": "x"}, {"actions": [None, 1, "x", []]}, {"kind": "dungeon_trace", "rooms": "x"},
                    {"kind": "dungeon_trace", "rooms": [None, {"actions": 5}]}, {"actions": [{"intent": "attack"}]},
                    {"actions": [{"seq": True, "round": 1, "actor_id": "a", "actor_name": "A", "intent": {"type": "dash"}}]},
                    {"actions": [{"seq": 1, "round": 10**9, "actor_id": "a", "actor_name": "A", "intent": {"type": "dash"}}]}):
            with self.subTest(bad=str(bad)[:60]):
                self.assertIsNone(pick_decision_question(bad, RID))
        nasty = {"actions": [{"seq": 1, "round": 1, "actor_id": "a", "actor_name": "<img src=x onerror=alert(1)>" + "A" * 500,
                              "intent": {"type": "attack", "target_ids": [{"x": 1}], "action": "‮\x00`${x}`" * 50}}]}
        q = pick_decision_question(nasty, RID)
        assert q is not None
        for ch in "<>`$\x00‮{}=":
            self.assertNotIn(ch, q["text"])
        self.assertLess(len(q["text"]), 300)
        huge = {"actions": [{"seq": i, "round": 1, "actor_id": f"a{i}", "actor_name": f"A{i}", "intent": {"type": "dash"}}
                            for i in range(50_000)]}
        self.assertIsNotNone(pick_decision_question(huge, RID))


class TestValidateFeedback(unittest.TestCase):
    Q = {"id": "q_0123456789abcdef", "text": "t", "decision_ref": {}}

    def test_good_payloads(self) -> None:
        self.assertEqual(validate_feedback(_good(self.Q), self.Q), [])
        self.assertEqual(validate_feedback(_good(None), None), [])

    def test_bad_payloads(self) -> None:
        cases: list[tuple[str, Any]] = [
            ("run_id", lambda p: p.update(run_id="r_bad")),
            ("ratings", lambda p: p["ratings"].update(fun=6)),
            ("ratings", lambda p: p["ratings"].update(fun=True)),
            ("ratings", lambda p: p["ratings"].pop("clarity")),
            ("ratings", lambda p: p["ratings"].update(extra=1)),
            ("text", lambda p: p.update(text="too short")),
            ("text", lambda p: p.update(text="x" * 100)),
            ("text", lambda p: p.update(text="word " * 2000)),
            ("text", lambda p: p.update(text=None)),
            ("answer", lambda p: p.pop("answer")),
            ("answer", lambda p: p["answer"].update(question_id="q_ffffffffffffffff")),
            ("answer", lambda p: p["answer"].update(text="short")),
            ("Unknown", lambda p: p.update(trace={"faked": True})),
        ]
        for want, mutate in cases:
            payload = json.loads(json.dumps(_good(self.Q)))
            mutate(payload)
            with self.subTest(want=want, payload=str(payload)[:80]):
                errs = validate_feedback(payload, self.Q)
                self.assertTrue(errs)
                self.assertTrue(any(want in e for e in errs), errs)
        self.assertTrue(validate_feedback(_good(self.Q), None), "no question means no answer")
        self.assertEqual(validate_feedback([], None), ["Feedback must be a JSON object."])


if __name__ == "__main__":
    unittest.main()
