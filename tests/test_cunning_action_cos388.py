"""opendm COS-388: SRD 5.2 Rogue level 2, Cunning Action: Dash, Disengage or Hide as a Bonus Action.
Before, only Hide could be (skill_action, CoS 5743); a rogue's Dash or Disengage spent the Action,
and the legal actions listed no Bonus Action for it. Like Hide, each takes the Bonus Action while
that's free (her Action stays for an attack), unless she asks to use the Action."""
from __future__ import annotations

import unittest
from typing import Any

from srd2024.engine.combat import compute_legal_actions, step
from srd2024.engine.store import RulesStore
from test_m6_class_features import _fighter_sb, _rogue_sb, _start


class CunningActionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def _fight(self, pc: dict[str, Any]) -> dict[str, Any]:
        return _start(self.rules, [
            {"id": "pc", "side": "party", "statblock": pc, "position": {"x": 0, "y": 0}},
            {"id": "foe", "side": "enemy", "monster": "goblin-warrior", "position": {"x": 5, "y": 0}},
        ], init_rolls=[20, 1])

    def _ok(self, st: dict[str, Any], intent: dict[str, Any]) -> dict[str, Any]:
        r = step(st, {"actor_id": "pc", **intent}, self.rules)
        self.assertEqual(r["status"], "ok", r.get("error"))
        return r

    def _refused(self, st: dict[str, Any], intent: dict[str, Any]) -> str:
        r = step(st, {"actor_id": "pc", **intent}, self.rules)
        self.assertNotEqual(r["status"], "ok")
        return str(r.get("error"))

    @staticmethod
    def _res(r: dict[str, Any]) -> tuple[bool, bool]:
        res = r["state"]["combatants"]["pc"]["turn_resources"]
        return bool(res["action"]), bool(res["bonus_action"])

    def test_level_2_rogue_dashes_with_the_bonus_action_and_keeps_the_action(self) -> None:
        st = self._fight(_rogue_sb(self.rules, 2))
        before = int(st["combatants"]["pc"]["movement_remaining_ft"])
        r = self._ok(st, {"type": "dash"})
        self.assertEqual(self._res(r), (True, False))
        self.assertGreater(int(r["state"]["combatants"]["pc"]["movement_remaining_ft"]), before)
        [ev] = [e for e in r["events"] if e.get("type") == "action_dash"]
        self.assertEqual(ev.get("spent"), "bonus_action")
        self.assertTrue(any("Cunning Action" in h for h in r["narrative_hooks"]))
        # her Action is still there: she can attack
        self.assertIn("attack", r["legal_actions"]["actions"])

    def test_level_2_rogue_disengages_with_the_bonus_action_and_keeps_the_action(self) -> None:
        r = self._ok(self._fight(_rogue_sb(self.rules, 2)), {"type": "disengage"})
        self.assertEqual(self._res(r), (True, False))
        self.assertTrue(r["state"]["combatants"]["pc"]["turn_resources"]["disengaged"])
        [ev] = [e for e in r["events"] if e.get("type") == "action_disengage"]
        self.assertEqual(ev.get("spent"), "bonus_action")

    def test_hide_still_takes_the_bonus_action(self) -> None:
        r = self._ok(self._fight(_rogue_sb(self.rules, 2)), {"type": "skill_action", "action": "hide"})
        self.assertEqual(self._res(r), (True, False))

    def test_after_an_attack_the_bonus_action_still_dashes_and_then_both_are_spent(self) -> None:
        st = self._fight(_rogue_sb(self.rules, 2))
        st = self._ok(st, {"type": "dodge"})["state"]  # her Action
        r = self._ok(st, {"type": "disengage"})
        self.assertEqual(self._res(r), (False, False))
        self.assertIn("no Action remaining", self._refused(r["state"], {"type": "dash"}))

    def test_asked_to_use_the_action_it_uses_the_action(self) -> None:
        r = self._ok(self._fight(_rogue_sb(self.rules, 2)), {"type": "dash", "as": "action"})
        self.assertEqual(self._res(r), (False, True))
        [ev] = [e for e in r["events"] if e.get("type") == "action_dash"]
        self.assertEqual(ev.get("spent"), "action")

    def test_without_cunning_action_dash_and_disengage_cost_the_action(self) -> None:
        for sb in (_rogue_sb(self.rules, 1), _fighter_sb(self.rules, 5)):
            for kind in ("dash", "disengage"):
                with self.subTest(kind=kind):
                    st = self._fight(sb)
                    self.assertEqual(self._res(self._ok(st, {"type": kind})), (False, True))
                    self.assertIn("Bonus Action", self._refused(st, {"type": kind, "as": "bonus_action"}))
        st = self._fight(_rogue_sb(self.rules, 2))
        self.assertIn("Bonus Action", self._refused(st, {"type": "dodge", "as": "bonus_action"}))
        self.assertIn("as must be", self._refused(st, {"type": "dash", "as": "free"}))

    def test_the_legal_actions_list_cunning_action_while_the_bonus_action_is_free(self) -> None:
        st = self._fight(_rogue_sb(self.rules, 2))
        bonus = compute_legal_actions(st, self.rules)["bonus_actions"]
        for x in ("dash", "disengage", "hide"):
            self.assertIn(x, bonus)
        spent = self._ok(st, {"type": "dash"})["state"]
        self.assertFalse({"dash", "disengage", "hide"} & set(compute_legal_actions(spent, self.rules)["bonus_actions"]))
        self.assertFalse({"dash", "disengage", "hide"} & set(
            compute_legal_actions(self._fight(_rogue_sb(self.rules, 1)), self.rules)["bonus_actions"]))


if __name__ == "__main__":
    unittest.main()
