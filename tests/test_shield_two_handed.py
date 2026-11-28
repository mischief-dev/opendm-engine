"""#132: a donned Shield and a Two-Handed attack don't mix (SRD 5.2).

A Two-Handed weapon "requires two hands when you attack with it", and donning or doffing a Shield takes the Utilize
action. The engine kept the Shield's +2 AC while the preset fighter swung a greatsword. Now (Patrick's engine-only
design): a PC with a Shield starts with it donned and its Two-Handed weapons in `stowed_weapons`; `doff_shield` and
`don_shield` (each the Utilize action) move the AC bonus and the weapons; a Two-Handed attack while shielded is refused.

Also here: a miss that a Heroic Inspiration reroll replaced no longer earns damage or mastery credit in scoring.
"""

from __future__ import annotations

import copy
import unittest
from typing import Any

from srd2024.arena import load_scenario
from srd2024.arena.scenarios import _SPEC_BRAM_L1, _SPEC_TALIA_L1
from srd2024.arena.scoring import score_match
from srd2024.engine.character import compile_character
from srd2024.engine.combat import _melee_reach_and_attack, compute_legal_actions, step
from srd2024.engine.store import RulesStore


class TestShieldAndTwoHandedWeapons(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()
        scen = load_scenario("goblin-ambush", cls.rules)
        cls.start = step(None, {"type": "start_encounter", "seed": 5, "combatants": scen["combatants"]}, cls.rules)["state"]

    def _bram_turn(self) -> dict[str, Any]:
        st = copy.deepcopy(self.start)
        st["active_index"] = st["turn_order"].index("pc-bram")
        st["combatants"]["pc-bram"]["position"] = {"x": 0, "y": 0}
        st["combatants"]["goblin-1"]["position"] = {"x": 5, "y": 0}
        st["combatants"]["goblin-2"]["position"] = {"x": 40, "y": 0}
        return st

    def _do(self, st, intent_type: str, **kw) -> dict[str, Any]:
        return step(st, {"type": intent_type, "actor_id": "pc-bram", **kw}, self.rules)

    def _next_bram_turn(self, st) -> dict[str, Any]:
        st = step(st, {"type": "end_turn", "actor_id": "pc-bram"}, self.rules)["state"]
        while st["turn_order"][st["active_index"]] != "pc-bram":
            st = step(st, {"type": "end_turn"}, self.rules)["state"]
        return st

    def test_statblock_carries_the_shield_bonus(self) -> None:
        self.assertEqual(compile_character(copy.deepcopy(_SPEC_BRAM_L1), self.rules)["statblock"]["shield_ac_bonus"], 2)
        self.assertEqual(compile_character(copy.deepcopy(_SPEC_TALIA_L1), self.rules)["statblock"]["shield_ac_bonus"], 0)

    def test_shielded_pc_starts_with_two_handed_weapons_stowed(self) -> None:
        bram = self.start["combatants"]["pc-bram"]
        self.assertTrue(bram["shield_donned"])
        self.assertEqual(bram["ac"], 19)
        self.assertEqual([w["slug"] for w in bram["weapons"]], ["longsword", "javelin"])
        self.assertEqual([w["slug"] for w in bram["stowed_weapons"]], ["shortbow"])
        talia = self.start["combatants"]["pc-talia"]
        for key in ("shield_donned", "stowed_weapons", "shield_ac_bonus"):
            self.assertNotIn(key, talia, "PCs without a Shield keep their state shape")

    def test_two_handed_attacks_are_refused_while_shielded(self) -> None:
        st = self._bram_turn()
        r = self._do(st, "attack", target_id="goblin-2", weapon="shortbow")
        self.assertEqual(r["status"], "invalid_intent")
        self.assertIn("needs two hands", r["error"])
        self.assertIn("doff_shield", r["error"])
        r = self._do(st, "attack", target_id="goblin-1", weapon="longsword", two_handed=True)
        self.assertEqual(r["status"], "invalid_intent", "Versatile two-handed needs the Shield off too")
        self.assertIn("needs two hands", r["error"])
        self.assertEqual(self._do(st, "attack", target_id="goblin-1", weapon="longsword")["status"], "ok",
                         "one-handed Versatile is fine")

    def test_doff_then_don_moves_ac_and_weapons_and_costs_the_action(self) -> None:
        st = self._bram_turn()
        r = self._do(st, "doff_shield")
        self.assertEqual(r["status"], "ok", r.get("error"))
        bram = r["state"]["combatants"]["pc-bram"]
        self.assertFalse(bram["shield_donned"])
        self.assertEqual(bram["ac"], 17)
        self.assertIn("shortbow", [w["slug"] for w in bram["weapons"]])
        self.assertEqual(bram["stowed_weapons"], [])
        self.assertFalse(bram["turn_resources"]["action"], "Utilize spends the Action")
        ev = next(e for e in r["events"] if e["type"] == "shield_doffed")
        self.assertEqual((ev["ac_before"], ev["ac_after"]), (19, 17))
        self.assertEqual(self._do(r["state"], "attack", target_id="goblin-2", weapon="shortbow")["status"], "invalid_intent",
                         "no Action left this turn")

        st2 = self._next_bram_turn(r["state"])
        shot = self._do(st2, "attack", target_id="goblin-2", weapon="shortbow")
        self.assertEqual(shot["status"], "ok", shot.get("error"))
        st3 = self._next_bram_turn(shot["state"])
        donned = self._do(st3, "don_shield")
        self.assertEqual(donned["status"], "ok", donned.get("error"))
        bram = donned["state"]["combatants"]["pc-bram"]
        self.assertEqual((bram["shield_donned"], bram["ac"]), (True, 19))
        self.assertEqual([w["slug"] for w in bram["stowed_weapons"]], ["shortbow"])
        self.assertTrue(any(e["type"] == "shield_donned" for e in donned["events"]))

    def test_legal_actions_offer_doff_or_don(self) -> None:
        st = self._bram_turn()
        acts = compute_legal_actions(st, self.rules)["actions"]
        self.assertIn("doff_shield", acts)
        self.assertNotIn("don_shield", acts)
        self.assertNotIn("shortbow", compute_legal_actions(st, self.rules).get("weapons") or [])
        st2 = self._next_bram_turn(self._do(st, "doff_shield")["state"])
        acts = compute_legal_actions(st2, self.rules)["actions"]
        self.assertIn("don_shield", acts)
        self.assertNotIn("doff_shield", acts)
        talia = copy.deepcopy(self.start)
        talia["active_index"] = talia["turn_order"].index("pc-talia")
        acts = compute_legal_actions(talia, self.rules)["actions"]
        self.assertNotIn("doff_shield", acts)
        self.assertNotIn("don_shield", acts)

    def test_refusals(self) -> None:
        st = self._bram_turn()
        self.assertIn("already donned", self._do(st, "don_shield")["error"])
        st_t = copy.deepcopy(self.start)
        st_t["active_index"] = st_t["turn_order"].index("pc-talia")
        r = step(st_t, {"type": "doff_shield", "actor_id": "pc-talia"}, self.rules)
        self.assertIn("has no Shield", r["error"])
        other = copy.deepcopy(self.start)
        other["active_index"] = other["turn_order"].index("goblin-1")
        self.assertIn("turn", step(other, {"type": "doff_shield", "actor_id": "pc-bram"}, self.rules)["error"])

    def test_opportunity_attacks_use_a_one_handed_weapon(self) -> None:
        rules = self.rules
        scen = load_scenario("crypt-of-ghouls", rules)
        st = step(None, {"type": "start_encounter", "seed": 2, "combatants": scen["combatants"]}, rules)["state"]
        aldric = st["combatants"]["pc-aldric"]
        self.assertIn("greatsword", [w["slug"] for w in aldric["stowed_weapons"]])
        _, oa_weapon, _ = _melee_reach_and_attack(aldric)
        self.assertIsNotNone(oa_weapon)
        self.assertFalse("two-handed" in (oa_weapon.get("properties") or []), oa_weapon.get("slug"))


class TestRerolledMissIsNotScored(unittest.TestCase):
    """The Graze from a miss that a Heroic Inspiration reroll replaced was rolled back, so it earns no credit."""

    @staticmethod
    def _transcript(*, reroll: bool) -> dict[str, Any]:
        combatants = {
            "pc-a": {"id": "pc-a", "side": "party", "hp": 10, "hp_max": 10, "alive": True},
            "gob": {"id": "gob", "side": "enemy", "hp": 10, "hp_max": 10, "alive": True},
        }

        def act(seq: int, intent: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any]:
            return {"seq": seq, "round": 1, "turn_index": 0, "actor_id": "pc-a", "side": "party",
                    "first_attempt_legal": True, "intent": intent, "events": events, "state_diff": {}}

        attack = {"type": "attack", "actor_id": "pc-a", "target_id": "gob", "weapon": "greatsword"}
        miss = act(1, attack, [
            {"type": "attack_roll", "actor_id": "pc-a", "target_id": "gob", "hit": False},
            {"type": "mastery_triggered", "mastery": "graze", "actor_id": "pc-a", "target_id": "gob", "damage": 3},
            {"type": "damage_applied", "source_id": "pc-a", "target_id": "gob", "total_damage": 3,
             "hp_before": 10, "hp_after": 7, "breakdown": []},
        ])
        actions = [miss]
        if reroll:
            actions.append(act(2, {"type": "reroll", "actor_id": "pc-a"}, [
                {"type": "heroic_inspiration_spent", "actor_id": "pc-a"},
                {"type": "attack_roll", "actor_id": "pc-a", "target_id": "gob", "hit": True},
                {"type": "damage_applied", "source_id": "pc-a", "target_id": "gob", "total_damage": 9,
                 "hp_before": 10, "hp_after": 1, "breakdown": []},
            ]))
        actions.append(act(3, {"type": "end_turn", "actor_id": "pc-a"}, []))
        return {"winner": "draw", "rounds": 1, "config": {"max_rounds": 5},
                "initial_state": {"combatants": combatants}, "final_state": {"combatants": combatants}, "actions": actions}

    def test_replaced_miss_earns_no_damage_or_mastery_credit(self) -> None:
        m = score_match(self._transcript(reroll=True))["metrics"]
        self.assertEqual(m["effective_damage_dealt"], 9, "only the rerolled hit counts")
        self.assertEqual(m["mastery_triggers"], 0, "the rolled-back Graze earns nothing")

    def test_a_miss_that_stood_keeps_its_graze_credit(self) -> None:
        m = score_match(self._transcript(reroll=False))["metrics"]
        self.assertEqual(m["effective_damage_dealt"], 3)
        self.assertEqual(m["mastery_triggers"], 1)


if __name__ == "__main__":
    unittest.main()
