"""#120: the heuristic only casts Divine Smite (or Shining Smite) after a melee hit this turn.

The engine requires the smite to follow a melee weapon hit from earlier in the turn (#69, `last_melee_hit`). The
heuristic offered it before attacking, so it was rejected every time. In 21 Ashfall Keep runs that was 33
violations and 0 smites landed; after the fix it's 0 violations and 25 smites.
"""

from __future__ import annotations

import copy
import unittest
from typing import Any

from srd2024.arena import HeuristicTacticalDriver, run_match
from srd2024.arena.agents import _can_cast_spell_now
from srd2024.arena.dungeon import _SPEC_SEREN_L5
from srd2024.engine.store import RulesStore


class TestSmiteAfterHit(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def _me(self, **turn: Any) -> dict[str, Any]:
        res = {"action": True, "bonus_action": True, "reaction": True, **turn}
        return {"spellcasting": {"slots": {"1": 2, "2": 1}}, "turn_resources": res}

    def test_smites_need_a_melee_hit_first(self) -> None:
        for slug in ("divine-smite", "shining-smite"):
            rec = self.rules.get_spell(slug)
            with self.subTest(spell=slug):
                self.assertFalse(_can_cast_spell_now(slug, rec, self._me(), {1: 2, 2: 1})[0])
                hit = self._me(last_melee_hit={"target_id": "ghoul-1", "crit": False})
                self.assertTrue(_can_cast_spell_now(slug, rec, hit, {1: 2, 2: 1})[0])

    def test_other_bonus_action_spells_are_unaffected(self) -> None:
        rec = self.rules.get_spell("healing-word")
        self.assertTrue(_can_cast_spell_now("healing-word", rec, self._me(), {1: 2})[0])

    def test_heuristic_paladin_smites_without_violations(self) -> None:
        scen = {
            "id": "smite-120", "name": "Smite", "description": "Custom: #120 paladin smite.", "tier": 2,
            "party_level": 5, "max_rounds": 6,
            "party": [{"id": "pc-seren", "spec": copy.deepcopy(_SPEC_SEREN_L5), "position": {"x": 0, "y": 0}}],
            "enemies": [{"id": "ghoul-1", "monster": "ghoul", "name": "Ghoul", "position": {"x": 10, "y": 0}},
                        {"id": "ghoul-2", "monster": "ghoul", "name": "Ghoul", "position": {"x": 15, "y": 5}}],
        }
        r = self.rules
        smites = 0
        for seed in range(1, 9):
            t = run_match(scen, party_driver=HeuristicTacticalDriver(r), enemy_driver=HeuristicTacticalDriver(r),
                          rules=r, seed=seed)
            self.assertEqual([v["error"] for v in t["violations"] if v["actor_id"] == "pc-seren"], [], seed)
            smites += sum(1 for a in t["actions"] if a["intent"].get("spell") == "divine-smite")
        self.assertGreater(smites, 0, "the paladin still smites once it has hit")


if __name__ == "__main__":
    unittest.main()
