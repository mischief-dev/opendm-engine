"""SRD 5.2 Barbarian Rage (opendm playtest, CoS 4873/4874: Patrick approved option (a), Rage only).

Rage: a Bonus Action, uses from the class table (one back on a Short Rest, all on a Long Rest).
While raging: Resistance to Bludgeoning, Piercing and Slashing damage; Rage Damage on attacks
using Strength; Advantage on Strength saving throws; no spells and no Concentration. It lasts
until the end of his next turn, extended by an attack roll against an enemy; it ends if he is
Incapacitated.
"""

from __future__ import annotations

import copy
import unittest
from typing import Any

from srd2024.engine.combat import _StepTracker, _apply_damage_parts, _roll_save, compute_legal_actions, step
from srd2024.engine.dice import DeterministicRNG
from srd2024.engine.store import RulesStore

from test_m6_class_features import _compile_ok, _start


def _barbarian_sb(rules: RulesStore, level: int = 1) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "name": "Torin Ironhide", "species": "orc", "background": "soldier",
        "background_asi": {"str": 2, "con": 1}, "origin_feat": "savage-attacker", "class": "barbarian",
        "level": level, "ability_method": "point_buy",
        "base_abilities": {"str": 15, "dex": 14, "con": 14, "int": 8, "wis": 12, "cha": 8},
        "skill_proficiencies": ["athletics", "intimidation"],
        "equipment": {"armor": None, "shield": False, "weapons": ["greataxe", "handaxe", "javelin"]},
        "weapon_mastery_weapons": ["greataxe", "handaxe"],
    }
    if level >= 3:
        spec["subclass"] = "path-of-the-berserker"
    if level >= 4:
        spec["asi_choices"] = [{"level": lv, "type": "asi", "increases": {{4: "str", 8: "con", 12: "dex", 16: "wis", 19: "int"}[lv]: 2}}
                               for lv in (4, 8, 12, 16, 19) if lv <= level]
    return _compile_ok(rules, spec)


class TestBarbarianRage(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def _fight(self, level: int = 1) -> dict[str, Any]:
        return _start(self.rules, [
            {"id": "b1", "side": "party", "statblock": _barbarian_sb(self.rules, level), "position": {"x": 0, "y": 0}},
            {"id": "g1", "side": "enemy", "monster": "goblin-warrior", "position": {"x": 5, "y": 0}, "hp": 40},
        ], init_rolls=[20, 1])

    def _rage(self, st: dict[str, Any]) -> dict[str, Any]:
        res = step(st, {"type": "class_feature", "actor_id": "b1", "feature": "rage"}, self.rules)
        self.assertEqual(res["status"], "ok", res.get("error"))
        return res

    def test_uses_and_rage_damage_follow_the_class_table(self) -> None:
        for level, uses, dmg in ((1, 2, 2), (3, 3, 2), (6, 4, 2), (9, 4, 3), (12, 5, 3), (16, 5, 4), (17, 6, 4)):
            r = _barbarian_sb(self.rules, level)["class_resources_max"]["rage"]
            self.assertEqual((r["max"], r["damage_bonus"], r["recharge"]), (uses, dmg, "short_rest_one"), level)

    def test_rage_is_a_bonus_action_and_spends_a_use(self) -> None:
        st = self._fight()
        legal = compute_legal_actions(st, self.rules)
        self.assertIn("rage", legal["class_features"])
        self.assertIn("class_feature", legal["bonus_actions"])
        res = self._rage(st)
        b1 = res["state"]["combatants"]["b1"]
        self.assertFalse(b1["turn_resources"]["bonus_action"])
        self.assertTrue(b1["turn_resources"]["action"])
        self.assertEqual(b1["class_resources"]["rage"]["remaining"], 1)
        self.assertTrue(any(e.get("kind") == "rage" for e in b1["active_effects"]))
        again = step(res["state"], {"type": "class_feature", "actor_id": "b1", "feature": "rage"}, self.rules)
        self.assertNotEqual(again["status"], "ok")

    def test_rage_damage_adds_to_a_strength_attack(self) -> None:
        st = self._fight()
        plain = step(copy.deepcopy(st), {"type": "attack", "actor_id": "b1", "target_id": "g1", "weapon": "greataxe"},
                     self.rules, roll_overrides=[15, 6])
        raged = step(self._rage(st)["state"], {"type": "attack", "actor_id": "b1", "target_id": "g1",
                                               "weapon": "greataxe"}, self.rules, roll_overrides=[15, 6])
        hp = lambda r: r["state"]["combatants"]["g1"]["hp"]  # noqa: E731
        self.assertEqual(hp(plain) - hp(raged), 2)

    def test_resistance_to_bludgeoning_piercing_and_slashing_only(self) -> None:
        st = self._rage(self._fight())["state"]
        b1 = st["combatants"]["b1"]
        start = b1["hp"]
        tr = _StepTracker(st)
        _apply_damage_parts(st, "b1", [{"amount": 6, "type": "slashing"}], self.rules, DeterministicRNG(1), tr)
        self.assertEqual(start - b1["hp"], 3)
        _apply_damage_parts(st, "b1", [{"amount": 4, "type": "fire"}], self.rules, DeterministicRNG(1), tr)
        self.assertEqual(start - b1["hp"], 7)

    def test_advantage_on_strength_saves(self) -> None:
        st = self._rage(self._fight())["state"]
        ev = _roll_save(st, "b1", "str", 12, self.rules, DeterministicRNG(3), _StepTracker(st))
        self.assertEqual(ev.get("mode"), "advantage")
        ev = _roll_save(st, "b1", "dex", 12, self.rules, DeterministicRNG(3), _StepTracker(st))
        self.assertNotEqual(ev.get("mode"), "advantage")

    def test_rage_lasts_while_he_attacks_and_ends_when_he_does_not(self) -> None:
        st = self._rage(self._fight())["state"]
        st = step(st, {"type": "end_turn", "actor_id": "b1"}, self.rules)["state"]  # the turn he raged: kept
        self.assertTrue(any(e.get("kind") == "rage" for e in st["combatants"]["b1"]["active_effects"]))
        st = step(st, {"type": "end_turn", "actor_id": "g1"}, self.rules)["state"]
        res = step(st, {"type": "attack", "actor_id": "b1", "target_id": "g1", "weapon": "greataxe"},
                   self.rules, roll_overrides=[15, 6])
        st = step(res["state"], {"type": "end_turn", "actor_id": "b1"}, self.rules)["state"]  # attacked: kept
        self.assertTrue(any(e.get("kind") == "rage" for e in st["combatants"]["b1"]["active_effects"]))
        st = step(st, {"type": "end_turn", "actor_id": "g1"}, self.rules)["state"]
        res = step(st, {"type": "end_turn", "actor_id": "b1"}, self.rules)  # no attack: it ends
        self.assertFalse(any(e.get("kind") == "rage" for e in res["state"]["combatants"]["b1"]["active_effects"]))
        self.assertIn("rage_ended", [e["type"] for e in res["events"]])

    def _no_attack_turn(self, st: dict[str, Any]) -> dict[str, Any]:
        st = step(st, {"type": "end_turn", "actor_id": "b1"}, self.rules)["state"]  # the turn he raged: kept
        return step(st, {"type": "end_turn", "actor_id": "g1"}, self.rules)["state"]

    def test_a_bonus_action_extends_the_rage(self) -> None:
        """CoS 5489 (1): SRD 5.2 extends Rage by a Bonus Action too, not only an attack roll."""
        st = self._no_attack_turn(self._rage(self._fight())["state"])
        legal = compute_legal_actions(st, self.rules)
        self.assertIn("rage", legal["class_features"])  # while raging: "rage" extends it
        res = step(st, {"type": "class_feature", "actor_id": "b1", "feature": "rage"}, self.rules)
        self.assertEqual(res["status"], "ok", res.get("error"))
        self.assertIn("rage_extended", [e["type"] for e in res["events"]])
        b1 = res["state"]["combatants"]["b1"]
        self.assertFalse(b1["turn_resources"]["bonus_action"])
        self.assertEqual(b1["class_resources"]["rage"]["remaining"], 1)  # extending spends no use
        st = step(res["state"], {"type": "end_turn", "actor_id": "b1"}, self.rules)["state"]
        self.assertTrue(any(e.get("kind") == "rage" for e in st["combatants"]["b1"]["active_effects"]))
        again = step(res["state"], {"type": "class_feature", "actor_id": "b1", "feature": "rage"}, self.rules)
        self.assertNotEqual(again["status"], "ok")  # one Bonus Action a turn

    def test_forcing_an_enemy_to_save_extends_the_rage(self) -> None:
        """CoS 5489 (1): an enemy's save on his turn, from what he did, extends it like an attack roll."""
        st = self._no_attack_turn(self._rage(self._fight())["state"])
        _roll_save(st, "g1", "str", 13, self.rules, DeterministicRNG(3), _StepTracker(st), reason="topple_mastery")
        res = step(st, {"type": "end_turn", "actor_id": "b1"}, self.rules)
        self.assertTrue(any(e.get("kind") == "rage" for e in res["state"]["combatants"]["b1"]["active_effects"]))
        self.assertNotIn("rage_ended", [e["type"] for e in res["events"]])

    def test_saves_he_didnt_force_never_extend_it(self) -> None:
        for reason, who in (("Death Burst", "g1"), ("end_turn_save_frightened", "g1"), ("save", "b1")):
            st = self._no_attack_turn(self._rage(self._fight())["state"])
            _roll_save(st, who, "con", 13, self.rules, DeterministicRNG(3), _StepTracker(st), reason=reason)
            res = step(st, {"type": "end_turn", "actor_id": "b1"}, self.rules)
            self.assertIn("rage_ended", [e["type"] for e in res["events"]], reason)

    def test_no_spells_while_raging(self) -> None:
        st = self._rage(self._fight())["state"]
        res = step(st, {"type": "cast_spell", "actor_id": "b1", "spell": "fire-bolt", "target_ids": ["g1"]}, self.rules)
        self.assertNotEqual(res["status"], "ok")
        self.assertIn("raging", str(res.get("error")))


if __name__ == "__main__":
    unittest.main()
