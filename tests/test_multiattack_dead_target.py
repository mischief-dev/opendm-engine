"""opendm CoS 8004, Patrick's Mira Vos vs a ghoul in the Old Oil Cistern: Bite 1 hit her at 0 HP for
more than her max HP (Dead, massive damage), and Bite 2 still swung at her body. A Multiattack stops
at a dead target (or moves to the next living one it named)."""

from __future__ import annotations

import unittest
from typing import Any

from srd2024.engine.combat import step
from srd2024.engine.store import RulesStore

from tests.test_stage4_engine_hardening import _make_fighter, _start


class TestMultiattackDeadTarget(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()
        cls.fighter = _make_fighter(cls.rules, name="Mira", level=1, weapons=["longsword"], mastery_weapons=["longsword"])

    def _bite_twice(self, rolls: list[int], *, also: bool = False) -> dict[str, Any]:
        cs = [
            {"id": "ghoul", "side": "enemy", "monster": "ghoul", "position": {"x": 5, "y": 0}},
            {"id": "pc", "side": "party", "statblock": self.fighter, "position": {"x": 0, "y": 0}},
        ]
        if also:
            cs.append({"id": "pc2", "side": "party", "statblock": self.fighter, "position": {"x": 5, "y": 5}})
        st = _start(self.rules, cs)
        pc = st["combatants"]["pc"]
        pc["hp"], pc["hp_max"] = 0, 14
        pc["conditions"] += [{"condition": "unconscious", "duration": "indefinite"},
                             {"condition": "prone", "duration": "indefinite"}]
        targets = ["pc", "pc", "pc2"] if also else ["pc"]  # both Bites at her, then her friend
        res = step(st, {"type": "attack", "actor_id": "ghoul", "action": "Multiattack", "target_ids": targets},
                   self.rules, roll_overrides=rolls)
        self.assertEqual(res["status"], "ok", res.get("error"))
        return res

    @staticmethod
    def _of(res: dict[str, Any], kind: str) -> list[dict[str, Any]]:
        return [e for e in res["events"] if e["type"] == kind]

    # Advantage vs Unconscious (two d20s); a hit within 5 ft is a crit: 2d6+2 piercing, 2d6 necrotic.
    KILL = [15, 15, 6, 6, 3, 3, 15, 15, 6, 6, 3, 3]  # 6+6+2 + 3+3 = 20 >= 14: Dead (massive damage)

    def test_bite_two_never_swings_at_a_dead_target(self) -> None:
        res = self._bite_twice(self.KILL)
        died = self._of(res, "combatant_died")
        self.assertEqual([d["reason"] for d in died], ["massive_damage"])
        self.assertEqual(len(self._of(res, "attack_roll") or self._of(res, "attack")), 1, "one Bite, then it stops")
        self.assertEqual([e["reason"] for e in self._of(res, "multiattack_stopped")], ["target_dead"])
        self.assertFalse(self._of(res, "pc_unconscious"))
        self.assertFalse([e for e in self._of(res, "damage_applied") if e["target_id"] == "pc"][1:],
                         "no damage after she died")

    def test_it_moves_to_the_next_living_target_it_named(self) -> None:
        res = self._bite_twice(self.KILL, also=True)
        hit = [e["target_id"] for e in self._of(res, "damage_applied")]
        self.assertEqual(hit[0], "pc")
        self.assertNotIn("pc", hit[1:])
        self.assertFalse(self._of(res, "multiattack_stopped"))

    def test_a_living_target_still_takes_both_bites(self) -> None:
        st_rolls = [15, 15, 1, 1, 1, 1, 15, 15, 1, 1, 1, 1]  # 1+1+2 + 1+1 = 6 < 14: two failures each, alive
        res = self._bite_twice(st_rolls)
        self.assertEqual(len([e for e in self._of(res, "damage_applied") if e["target_id"] == "pc"]), 2)


if __name__ == "__main__":
    unittest.main()
