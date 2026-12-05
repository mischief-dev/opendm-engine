"""opendm CoS 5743: an action resolved by an ability check in a fight (Hide, Search, Study,
Influence, Utilize, any other check) costs the Action, or for Hide a Bonus Action with Cunning
Action (SRD 5.2 Rogue level 2). Live replay on opendm 0da6ef5: a level 1 rogue dodged and then hid
in the same turn, because nothing charged the Hide."""
from __future__ import annotations

import unittest
from typing import Any

from srd2024.engine.combat import step
from srd2024.engine.store import RulesStore
from test_m6_class_features import _fighter_sb, _rogue_sb, _start


class SkillActionTests(unittest.TestCase):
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

    def test_level_1_rogue_dodge_then_hide_is_refused(self) -> None:
        st = self._ok(self._fight(_rogue_sb(self.rules, 1)), {"type": "dodge"})["state"]
        self.assertIn("no Action remaining", self._refused(st, {"type": "skill_action", "action": "hide"}))

    def test_level_1_rogue_hide_alone_spends_the_action(self) -> None:
        r = self._ok(self._fight(_rogue_sb(self.rules, 1)), {"type": "skill_action", "action": "hide"})
        res = r["state"]["combatants"]["pc"]["turn_resources"]
        self.assertEqual((res["action"], res["bonus_action"]), (False, True))
        ev = [e for e in r["events"] if e.get("type") == "action_skill"]
        self.assertEqual([(e.get("action"), e.get("spent")) for e in ev], [("hide", "action")])
        self.assertIn("no Action remaining", self._refused(r["state"], {"type": "dodge"}))

    def test_level_2_rogue_hides_with_cunning_action_and_keeps_the_action(self) -> None:
        st = self._fight(_rogue_sb(self.rules, 2))
        r = self._ok(st, {"type": "skill_action", "action": "hide"})
        res = r["state"]["combatants"]["pc"]["turn_resources"]
        self.assertEqual((res["action"], res["bonus_action"]), (True, False))
        self.assertTrue(any("Cunning Action" in h for h in r["narrative_hooks"]))
        # dodge, then hide: the Bonus Action pays for it
        st2 = self._ok(self._ok(st, {"type": "dodge"})["state"], {"type": "skill_action", "action": "hide"})["state"]
        self.assertFalse(st2["combatants"]["pc"]["turn_resources"]["bonus_action"])
        # both spent: refused
        self.assertIn("no Action remaining", self._refused(st2, {"type": "skill_action", "action": "hide"}))
        # asked to use the Action: the Action
        r3 = self._ok(st, {"type": "skill_action", "action": "hide", "as": "action"})
        res3 = r3["state"]["combatants"]["pc"]["turn_resources"]
        self.assertEqual((res3["action"], res3["bonus_action"]), (False, True))

    def test_only_hide_and_only_with_cunning_action_can_be_a_bonus_action(self) -> None:
        f = self._fight(_fighter_sb(self.rules, 5))
        self.assertIn("Bonus Action", self._refused(f, {"type": "skill_action", "action": "hide", "as": "bonus_action"}))
        r = self._fight(_rogue_sb(self.rules, 5))
        self.assertIn("Bonus Action", self._refused(r, {"type": "skill_action", "action": "search", "as": "bonus_action"}))

    def test_every_skill_action_costs_the_action(self) -> None:
        for action in ("search", "study", "influence", "utilize", "check"):
            with self.subTest(action=action):
                st = self._fight(_fighter_sb(self.rules, 5))
                st = self._ok(st, {"type": "skill_action", "action": action})["state"]
                self.assertFalse(st["combatants"]["pc"]["turn_resources"]["action"])
                self.assertIn("no Action remaining", self._refused(st, {"type": "skill_action", "action": action}))

    def test_bad_requests_are_refused(self) -> None:
        st = self._fight(_rogue_sb(self.rules, 1))
        self.assertIn("Unknown skill action", self._refused(st, {"type": "skill_action", "action": "sing"}))
        self.assertIn("as must be", self._refused(st, {"type": "skill_action", "action": "hide", "as": "free"}))
        r = step(st, {"type": "skill_action", "actor_id": "foe", "action": "hide"}, self.rules)
        self.assertIn("turn", str(r.get("error")))


if __name__ == "__main__":
    unittest.main()
