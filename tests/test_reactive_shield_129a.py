"""#129 part A: the engine's automatic Shield reaction.

(1) A Magic Initiate free cast of Shield is spent before any spell slot.
(3) `reaction_policy: "conserve"` (opt-in; "auto" stays the default) only spends a slot on Shield when the hit
    matters: expected damage >= 25% of current HP, or enough to drop the target. The last slot is kept for a hit that
    would drop it. Free casts and Magic Missile are always worth it.
Also #72 N1 (from #149): a reactive Shield keeps the attack's cover bonus.
"""

from __future__ import annotations

import copy
import unittest
from typing import Any

from srd2024.arena import load_scenario
from srd2024.engine.combat import CONSERVE_SHIELD_HP_FRACTION, _maybe_reactive_shield, _StepTracker, step
from srd2024.engine.store import RulesStore

_MI_SHIELD = {"feat": "magic-initiate", "list": "wizard", "ability": "int", "save_dc": 13, "attack_bonus": 5,
              "cantrips": ["fire-bolt", "light"], "spells": ["shield"], "free_casts": {"shield": 1}}


class TestReactiveShield129a(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()
        scen = load_scenario("goblin-ambush", cls.rules)
        cls.start = step(None, {"type": "start_encounter", "seed": 1, "combatants": scen["combatants"]}, cls.rules)["state"]

    def _goblin_turn(self, target: str = "pc-talia", **target_fields: Any) -> dict[str, Any]:
        st = copy.deepcopy(self.start)
        st["active_index"] = st["turn_order"].index("goblin-1")
        st["combatants"]["goblin-1"]["position"] = {"x": 0, "y": 5}
        st["combatants"][target]["position"] = {"x": 0, "y": 0}
        other = "pc-bram" if target == "pc-talia" else "pc-talia"
        st["combatants"][other]["position"] = {"x": 40, "y": 40}
        st["combatants"][target].update(target_fields)
        return st

    def _scimitar(self, st: dict[str, Any], target: str = "pc-talia", d20: int = 9) -> dict[str, Any]:
        """Goblin Scimitar (+4, 1d6+2 = 5.5 expected). d20 9 -> 13: hits AC 12, misses with Shield's +5."""
        r = step(st, {"type": "attack", "actor_id": "goblin-1", "action": "Scimitar", "target_ids": [target]},
                 self.rules, roll_overrides=[d20, 3, 3])
        self.assertEqual(r["status"], "ok", r.get("error"))
        return r

    @staticmethod
    def _shield(r: dict[str, Any]) -> dict[str, Any] | None:
        return next((e for e in r["events"] if e["type"] == "spell_cast" and e.get("spell") == "shield"), None)

    def _slots(self, r: dict[str, Any], cid: str = "pc-talia") -> dict[str, int]:
        return dict(r["state"]["combatants"][cid]["spellcasting"]["slots"])

    # -- default "auto" is unchanged -------------------------------------------------------------------------

    def test_auto_still_spends_a_slot_on_a_small_hit(self) -> None:
        st = self._goblin_turn(hp=8)
        r = self._scimitar(st)
        ev = self._shield(r)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["slot_level"], 1)
        self.assertNotIn("free_cast", ev, "slot casts keep the old event shape (no digest moves)")
        self.assertEqual(self._slots(r), {"1": 1})

    # -- (1) free cast first -----------------------------------------------------------------------------------

    def test_magic_initiate_free_cast_is_spent_before_a_slot(self) -> None:
        st = self._goblin_turn(feat_spellcasting=[copy.deepcopy(_MI_SHIELD)])
        r = self._scimitar(st)
        ev = self._shield(r)
        self.assertIsNotNone(ev)
        self.assertTrue(ev["free_cast"])
        free = next(e for e in r["events"] if e["type"] == "feat_free_cast_used")
        self.assertEqual((free["spell"], free["before"], free["after"], free["reaction"]), ("shield", 1, 0, True))
        self.assertEqual(self._slots(r), {"1": 2}, "no slot spent")
        talia = r["state"]["combatants"]["pc-talia"]
        self.assertEqual(talia["feat_spellcasting"][0]["free_casts"], {"shield": 0})
        self.assertFalse(talia["turn_resources"]["reaction"])
        self.assertFalse(any(e["type"] == "attack_roll" and e["hit"] for e in r["events"]))

    def test_non_caster_with_magic_initiate_shield_uses_the_free_cast_only(self) -> None:
        st = self._goblin_turn("pc-bram", ac=12, feat_spellcasting=[copy.deepcopy(_MI_SHIELD)])
        self.assertIsNone(st["combatants"]["pc-bram"].get("spellcasting"))
        r = self._scimitar(st, "pc-bram")
        self.assertTrue(self._shield(r)["free_cast"])
        st2 = copy.deepcopy(r["state"])
        st2["combatants"]["pc-bram"]["turn_resources"]["reaction"] = True
        st2["combatants"]["pc-bram"]["active_effects"] = []
        st2["combatants"]["goblin-1"]["turn_resources"]["action"] = True
        r2 = self._scimitar(st2, "pc-bram")
        self.assertIsNone(self._shield(r2), "no free cast left and no slots: no Shield")

    # -- (3) conserve ----------------------------------------------------------------------------------------

    def test_conserve_skips_a_small_hit(self) -> None:
        st = self._goblin_turn(hp=30, hp_max=30, reaction_policy="conserve")  # 5.5 < 25% of 30
        r = self._scimitar(st)
        self.assertIsNone(self._shield(r))
        self.assertEqual(self._slots(r), {"1": 2})
        self.assertTrue(r["state"]["combatants"]["pc-talia"]["turn_resources"]["reaction"], "reaction kept")

    def test_conserve_shields_a_hit_that_matters(self) -> None:
        self.assertEqual(CONSERVE_SHIELD_HP_FRACTION, 0.25)
        st = self._goblin_turn(hp=20, hp_max=30, reaction_policy="conserve")  # 5.5 >= 25% of 20
        r = self._scimitar(st)
        self.assertIsNotNone(self._shield(r))
        self.assertEqual(self._slots(r), {"1": 1})

    def test_conserve_keeps_the_last_slot_unless_the_hit_would_drop_the_target(self) -> None:
        st = self._goblin_turn(hp=8, reaction_policy="conserve")
        st["combatants"]["pc-talia"]["spellcasting"]["slots"] = {"1": 1}
        self.assertIsNone(self._shield(self._scimitar(st)), "5.5 vs 8 HP with one slot left: keep it")
        st["combatants"]["pc-talia"]["hp"] = 5
        r = self._scimitar(st)
        self.assertIsNotNone(self._shield(r), "5.5 would drop 5 HP: spend the last slot")
        self.assertEqual(self._slots(r), {"1": 0})

    def test_conserve_always_uses_a_free_cast(self) -> None:
        st = self._goblin_turn(hp=30, hp_max=30, reaction_policy="conserve", feat_spellcasting=[copy.deepcopy(_MI_SHIELD)])
        r = self._scimitar(st)
        self.assertTrue(self._shield(r)["free_cast"])
        self.assertEqual(self._slots(r), {"1": 2})

    def test_conserve_still_shields_magic_missile(self) -> None:
        st = self._goblin_turn(hp=30, hp_max=30, reaction_policy="conserve")
        talia = st["combatants"]["pc-talia"]
        ac = _maybe_reactive_shield(st, "pc-talia", "goblin-1", {}, 0, 0, self.rules, _StepTracker(st),
                                    trigger="targeted_by_magic_missile", expected_damage=1.0)
        self.assertIsNotNone(ac)
        self.assertEqual(talia["spellcasting"]["slots"], {"1": 1})

    def test_manual_policy_casts_no_reaction_spell_but_keeps_opportunity_attacks(self) -> None:
        st = self._goblin_turn(hp=5, reaction_policy="manual", feat_spellcasting=[copy.deepcopy(_MI_SHIELD)])
        r = self._scimitar(st)
        self.assertIsNone(self._shield(r), "no Shield, from a slot or a free cast")
        self.assertEqual(self._slots(r), {"1": 2})
        self.assertIsNone(_maybe_reactive_shield(st, "pc-talia", "goblin-1", {}, 0, 0, self.rules, _StepTracker(st),
                                                 trigger="targeted_by_magic_missile"))
        # Opportunity Attacks still happen: the goblin walks away from Bram on "manual".
        st2 = copy.deepcopy(self.start)
        st2["active_index"] = st2["turn_order"].index("goblin-1")
        st2["combatants"]["pc-bram"].update(position={"x": 0, "y": 0}, reaction_policy="manual")
        st2["combatants"]["pc-talia"]["position"] = {"x": 40, "y": 40}
        st2["combatants"]["goblin-1"]["position"] = {"x": 5, "y": 0}
        mv = step(st2, {"type": "move", "actor_id": "goblin-1", "to": {"x": 20, "y": 0}}, self.rules, roll_overrides=[15, 4])
        self.assertTrue(any(e["type"] == "opportunity_attack" for e in mv["events"]), "OA still fires on manual")

    def test_none_policy_never_reacts(self) -> None:
        st = self._goblin_turn(hp=5, reaction_policy="none")
        self.assertIsNone(self._shield(self._scimitar(st)))

    # -- the policy comes from the start_encounter entry ------------------------------------------------------

    def test_start_encounter_carries_reaction_policy_from_the_entry(self) -> None:
        scen = load_scenario("goblin-ambush", self.rules)
        combatants = copy.deepcopy(scen["combatants"])
        for c in combatants:
            if c["id"] == "pc-talia":
                c["reaction_policy"] = "conserve"
            if c["id"] == "goblin-1":
                c["reaction_policy"] = "none"
        st = step(None, {"type": "start_encounter", "seed": 1, "combatants": combatants}, self.rules)["state"]
        self.assertEqual(st["combatants"]["pc-talia"]["reaction_policy"], "conserve")
        self.assertEqual(st["combatants"]["goblin-1"]["reaction_policy"], "none")
        self.assertNotIn("reaction_policy", st["combatants"]["pc-bram"], "only set when given")
        for c in combatants:
            if c["id"] == "pc-bram":
                c["reaction_policy"] = "manual"
        manual = step(None, {"type": "start_encounter", "seed": 1, "combatants": combatants}, self.rules)["state"]
        self.assertEqual(manual["combatants"]["pc-bram"]["reaction_policy"], "manual")
        for bad_value in ("off", [], {}, ["auto"], {"policy": "auto"}, 1, None):
            with self.subTest(reaction_policy=bad_value):
                combatants[0]["reaction_policy"] = bad_value
                bad = step(None, {"type": "start_encounter", "seed": 1, "combatants": combatants}, self.rules)
                self.assertEqual(bad["status"], "invalid_intent")
                self.assertIn("reaction_policy must be one of", bad["error"])

    # -- #72 N1 (from #149): Shield behind cover keeps the cover bonus ----------------------------------------

    def test_shield_behind_cover_keeps_the_cover_bonus(self) -> None:
        st = self._goblin_turn(hp=8)
        talia = st["combatants"]["pc-talia"]
        faced = int(talia["ac"]) + 2  # half cover, as the attack computed it
        ac = _maybe_reactive_shield(st, "pc-talia", "goblin-1", {"nat20": False}, faced, faced, self.rules,
                                    _StepTracker(st))
        self.assertEqual(ac, faced + 5, "Shield adds +5 to the AC the attack faced, cover included")


if __name__ == "__main__":
    unittest.main()
