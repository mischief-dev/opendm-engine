"""opendm COS-388 (SRD 5.2): one object interaction is free on a creature's turn; another takes the
Action (Utilize); with neither left it is refused. The free one comes back with the turn."""

from __future__ import annotations

import unittest
from typing import Any

from srd2024.engine.combat import step
from srd2024.engine.store import RulesStore
from test_m6_class_features import _fighter_sb, _start


class ObjectInteractionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def setUp(self) -> None:
        self.st = _start(self.rules, [
            {"id": "pc", "side": "party", "statblock": _fighter_sb(self.rules), "position": {"x": 0, "y": 0}},
            {"id": "foe", "side": "enemy", "monster": "goblin-warrior", "position": {"x": 30, "y": 0}},
        ], init_rolls=[20, 1])

    def _do(self, intent: dict[str, Any], who: str = "pc") -> dict[str, Any]:
        r = step(self.st, {"actor_id": who, **intent}, self.rules)
        if r["status"] == "ok":
            self.st = r["state"]
        return r

    def _spent(self, r: dict[str, Any]) -> str:
        return next(e["spent"] for e in r["events"] if e.get("type") == "object_interaction")

    def test_the_first_is_free_the_second_is_utilize_the_third_is_refused(self) -> None:
        r = self._do({"type": "interact", "what": "take"})
        self.assertEqual(r["status"], "ok", r.get("error"))
        self.assertEqual(self._spent(r), "free")
        res = self.st["combatants"]["pc"]["turn_resources"]
        self.assertTrue(res["action"])
        self.assertTrue(res["object_interaction_used"])
        self.assertIs(r["legal_actions"].get("free_object_interaction"), False)

        r = self._do({"type": "interact", "what": "give"})
        self.assertEqual((r["status"], self._spent(r)), ("ok", "action"))
        self.assertFalse(self.st["combatants"]["pc"]["turn_resources"]["action"])
        self.assertNotEqual(self._do({"type": "attack", "target_id": "foe"})["status"], "ok")  # the Action is gone

        r = self._do({"type": "interact", "what": "equip"})
        self.assertNotEqual(r["status"], "ok")
        self.assertIn("no Action remaining", str(r["error"]))

    def test_it_never_touches_the_bonus_action_or_movement(self) -> None:
        before = dict(self.st["combatants"]["pc"]["turn_resources"])
        feet = self.st["combatants"]["pc"]["movement_remaining_ft"]
        self._do({"type": "interact"})
        after = self.st["combatants"]["pc"]["turn_resources"]
        self.assertEqual(after["bonus_action"], before["bonus_action"])
        self.assertEqual(after["reaction"], before["reaction"])
        self.assertEqual(self.st["combatants"]["pc"]["movement_remaining_ft"], feet)

    def test_the_free_one_comes_back_with_her_next_turn(self) -> None:
        self._do({"type": "interact"})
        self._do({"type": "end_turn"})
        self._do({"type": "end_turn"}, who="foe")
        self.assertNotIn("object_interaction_used", self.st["combatants"]["pc"]["turn_resources"])
        self.assertEqual(self._spent(self._do({"type": "interact"})), "free")

    def test_not_on_another_s_turn(self) -> None:
        r = step(self.st, {"actor_id": "foe", "type": "interact"}, self.rules)
        self.assertNotEqual(r["status"], "ok")
        self.assertIn("turn", str(r["error"]))


if __name__ == "__main__":
    unittest.main()
