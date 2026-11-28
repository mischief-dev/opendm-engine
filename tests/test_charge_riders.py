"""#47: charge riders ("moved 20+ feet straight toward it immediately before the hit") aren't applied on every hit.

Before the fix the compiler made Minotaur Skeleton Gore's extra 2d8 unconditional and its Prone `on_hit`, and the
monster still graded `full`. The engine doesn't track a straight-line move before a hit, so a charge rider now
compiles as a `conditional: "charge"` part and an `on_charge` condition that the engine never applies, and the
monster lists `charge:<action>` in `unmodeled_clauses`.
"""

from __future__ import annotations

import json
import re
import unittest
from typing import Any

from srd2024.arena.agents import _monster_action_expected_damage
from srd2024.engine.combat import step
from srd2024.engine.store import RulesStore
from tests.helpers import REPO_ROOT

_CHARGE = re.compile(r"moved \d+\+? feet straight toward", re.I)


def _action(m: dict[str, Any], name: str) -> dict[str, Any]:
    return next(a for a in m["actions"] if a["name"] == name)


class TestChargeRiders(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def test_minotaur_skeleton_gore(self) -> None:
        m = self.rules.get_monster("minotaur-skeleton")
        gore = _action(m, "Gore")
        self.assertEqual([(p["dice"], p["conditional"]) for p in gore["damage_parts"]],
                         [("2d6+4", None), ("2d8", "charge")])
        self.assertEqual([(c["condition"], c["trigger"]) for c in gore["conditions_applied"]], [("prone", "on_charge")])
        self.assertEqual(m["coverage"], "partial")
        self.assertIn("charge:gore", m["provenance"]["unmodeled_clauses"])
        self.assertEqual(_action(m, "Slam")["damage_parts"][0]["conditional"], None)

    def test_rider_shapes(self) -> None:
        elk = _action(self.rules.get_monster("giant-elk"), "Ram")  # always-on Radiant 2d4, charge-only Bludgeoning 2d4
        self.assertEqual([(p["dice"], p["type"], p["conditional"]) for p in elk["damage_parts"]],
                         [("2d6+4", "bludgeoning", None), ("2d4", "radiant", None), ("2d4", "bludgeoning", "charge")])
        goat = _action(self.rules.get_monster("goat"), "Ram")  # "Hit: 1 ..., or 2 (1d4) ... if the goat moved"
        self.assertEqual([(p["dice"], p["conditional"]) for p in goat["damage_parts"]], [("1", None), ("1d4", "charge")])
        horse = _action(self.rules.get_monster("giant-seahorse"), "Ram")
        self.assertEqual([(p["dice"], p["conditional"]) for p in horse["damage_parts"]],
                         [("2d6+2", None), ("2d8+2", "charge")])
        gorgon = _action(self.rules.get_monster("gorgon"), "Gore")  # Prone only
        self.assertEqual([c["trigger"] for c in gorgon["conditions_applied"]], ["on_charge"])

    def test_every_charge_action_in_the_source_is_flagged(self) -> None:
        raw = json.loads((REPO_ROOT / "data/raw/2024/en/5e-SRD-Monsters.json").read_text(encoding="utf-8"))
        seen = 0
        for rec in raw:
            for act in rec.get("actions") or []:
                if not _CHARGE.search(act.get("desc") or ""):
                    continue
                seen += 1
                m = self.rules.get_monster(rec["index"])
                compiled = _action(m, act["name"])
                with self.subTest(monster=rec["index"], action=act["name"]):
                    self.assertTrue(compiled.get("charge_rider"))
                    self.assertEqual(m["coverage"], "partial")
                    self.assertIn(f"charge:{act['name'].lower()}", m["provenance"]["unmodeled_clauses"])
                    self.assertFalse(any(c["trigger"] == "on_hit" for c in compiled["conditions_applied"]),
                                     "a charge-only condition must not trigger on every hit")
        self.assertEqual(seen, 19)

    def test_engine_hit_skips_the_charge_rider(self) -> None:
        pc = {"id": "pc", "side": "party", "monster": "ogre", "position": {"x": 5, "y": 0}}  # Large: Prone could apply
        sk = {"id": "sk", "side": "enemy", "monster": "minotaur-skeleton", "position": {"x": 0, "y": 0}}
        st = step(None, {"type": "start_encounter", "seed": 3, "combatants": [sk, pc]}, self.rules,
                  roll_overrides=[20, 1])["state"]
        self.assertEqual(st["turn_order"][st["active_index"]], "sk")
        res = step(st, {"type": "attack", "actor_id": "sk", "action": "Gore", "target_ids": ["pc"]}, self.rules,
                   roll_overrides=[18, 6, 6, 8, 8])  # d20 18 hits; 2d6 = 12, +4. The 8s would be the charge 2d8.
        self.assertEqual(res["status"], "ok", res.get("error"))
        dmg = [e for e in res["events"] if e["type"] == "damage_applied"]
        self.assertEqual(sum(int(e["total_damage"]) for e in dmg), 16)
        self.assertNotIn("prone", res["state"]["combatants"]["pc"].get("conditions") or [])

    def test_heuristic_estimate_ignores_the_rider(self) -> None:
        m = self.rules.get_monster("minotaur-skeleton")
        dmg, _ = _monster_action_expected_damage(_action(m, "Gore"), m["actions"], None, None)
        self.assertAlmostEqual(dmg, 11.0)  # 2d6+4 only


if __name__ == "__main__":
    unittest.main()
