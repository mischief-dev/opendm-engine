"""opendm COS-388 (CoS 9436): a refusal for a spent Action or Bonus Action carries a structured
error_code ("no_action" / "no_bonus_action"), so callers never read the message's words. Other
refusals carry none."""

from __future__ import annotations

import unittest
from typing import Any

from srd2024.engine.combat import NO_ACTION_CODE, NO_BONUS_ACTION_CODE, step
from srd2024.engine.store import RulesStore
from test_m6_class_features import _fighter_sb, _rogue_sb, _start


class RefusalCodeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def _fight(self, sb: dict[str, Any]) -> dict[str, Any]:
        return _start(self.rules, [
            {"id": "pc", "side": "party", "statblock": sb, "position": {"x": 0, "y": 0}},
            {"id": "foe", "side": "enemy", "monster": "goblin-warrior", "position": {"x": 5, "y": 0}},
        ], init_rolls=[20, 1])

    def _go(self, st: dict[str, Any], intent: dict[str, Any]) -> dict[str, Any]:
        return step(st, {"actor_id": "pc", **intent}, self.rules)

    def test_an_attack_with_the_action_spent_is_no_action(self) -> None:
        st = self._fight(_fighter_sb(self.rules))
        st = self._go(st, {"type": "dodge"})["state"]
        r = self._go(st, {"type": "attack", "target_id": "foe", "weapon": "longsword"})
        self.assertNotEqual(r["status"], "ok")
        self.assertEqual(r.get("error_code"), NO_ACTION_CODE, r.get("error"))

    def test_a_bonus_action_spent_is_no_bonus_action(self) -> None:
        st = self._fight(_rogue_sb(self.rules, level=2))
        st = self._go(st, {"type": "dash"})["state"]  # Cunning Action: the Bonus Action
        r = self._go(st, {"type": "disengage", "as": "bonus_action"})
        self.assertNotEqual(r["status"], "ok")
        self.assertEqual(r.get("error_code"), NO_BONUS_ACTION_CODE, r.get("error"))

    def test_a_third_object_interaction_is_no_action(self) -> None:
        st = self._fight(_fighter_sb(self.rules))
        for _ in range(2):
            st = self._go(st, {"type": "interact"})["state"]
        self.assertEqual(self._go(st, {"type": "interact"}).get("error_code"), NO_ACTION_CODE)

    def test_other_refusals_carry_no_code(self) -> None:
        st = self._fight(_fighter_sb(self.rules))
        r = step(st, {"actor_id": "foe", "type": "attack", "target_id": "pc"}, self.rules)  # not its turn
        self.assertNotEqual(r["status"], "ok")
        self.assertNotIn("error_code", r)


if __name__ == "__main__":
    unittest.main()
