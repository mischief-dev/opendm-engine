"""#115: bench results must not depend on the Python version's float `sum()`.

Python 3.12 made built-in `sum()` of floats compensated (Neumaier), so it can round differently from 3.11's
left-to-right addition. In crypt-of-ghouls seed 12, round 5 (engine at the time), the heuristic's Fireball
(4 targets, one fire-vulnerable) and Lightning Bolt (5 targets) both score exactly 140 x 0.78 = 109.2. On 3.11,
plain `sum()` gave Fireball 109.19999999999999, so Lightning Bolt won by one ulp and the match flipped from a loss to
a win. Scoring now uses `math.fsum` (correctly rounded on every version) and rounds the score before comparing, so a
tie keeps the first spell in evaluation order everywhere.

The tie is pinned as Lyra's exact observation at that decision (tests/fixtures/tie_115_fireball_vs_lightning_obs.json,
an AI-vs-AI observation), not as a whole match, because later heuristic changes (#117, #130) reshape the match before
round 5. Before #116 this fixture gives Lightning Bolt on CPython 3.11 and Fireball on 3.14.
"""

from __future__ import annotations

import functools
import json
import operator
import unittest
from pathlib import Path
from unittest import mock

from srd2024.arena import HeuristicTacticalDriver, agents, dungeon, load_scenario, run_match
from srd2024.engine import combat
from srd2024.engine.store import RulesStore

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tie_115_fireball_vs_lightning_obs.json"

# Whole-match pin for _match() (crypt seed 12, pre-#132 loadout as #149 kept it).
# Re-pinned by #117: a heuristic turn in this match used to be cut short by the 6-intent cap because its moves counted.
# Re-pinned for #132 (#149): the final state carries Dorian's Shield keys (shield_donned, shield_ac_bonus,
# stowed_weapons). Re-pinned for #130: monsters now spend their Dash movement, which reshapes the fight before
# round 5 (Lyra casts Misty Step there now, so the Fireball/Lightning Bolt tie is covered by FIXTURE). Still an enemy
# win, and the same on every Python version. Re-pinned for route-aware movement: moves now route around hostile
# squares and Opportunity Attacks follow the route, which changes this fight's moves. Still an enemy win, and the
# same with 3.11 summation. Re-pinned for species traits (CoS 5272): Lyra (elf) now carries
# species_traits ["fey-ancestry"]; no roll or move changed (no Charmed save in this fight). Re-pinned for the
# auto-crit reason (CoS 5483): the fight's two auto-crits (ghoul-4 on a Paralyzed Dorian, mummy-1 on an Unconscious
# Aldric) now carry crit_reason/crit_condition; with those two fields removed the digest is the previous pin
# 4da6de67..., so no roll, move or outcome changed. Re-pinned for the Evoker's level 3 features (opendm COS-255):
# Lyra's missed cantrips now deal half damage (Potent Cantrip), and her sheet lists her Evocation Savant spells;
# with Potent Cantrip off and that list removed the digest is the previous pin e4f4b024..., and it's still an
# enemy win.
PINNED_DIGEST = "750eeb02a59a00837697353705a54702da7e1835e1ea00c974b9374e8f2b306b"


def _py311_sum(iterable, start=0):
    """Built-in sum() as CPython 3.11 computed floats: plain left-to-right addition."""
    return functools.reduce(operator.add, iterable, start)


def _py311_sums():
    return (mock.patch.object(agents, "sum", _py311_sum, create=True),
            mock.patch.object(combat, "sum", _py311_sum, create=True),
            mock.patch.object(dungeon, "sum", _py311_sum, create=True))


class TestFloatSumDeterminism(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()
        cls.obs = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def _decide(self) -> dict:
        return HeuristicTacticalDriver(self.rules).decide(json.loads(json.dumps(self.obs))).intent

    def _match(self) -> dict:
        r = self.rules
        # #132 (#149): crypt seed 12 with the pre-#132 loadout (Aldric's Shield logic off), as #149 kept it, so the
        # whole-match check plays the same fight it did when the tie was found. The tie itself is pinned by the
        # fixture above; this match pins PINNED_DIGEST.
        scen = load_scenario("crypt-of-ghouls", r)
        for c in scen["combatants"]:
            if c["id"] == "pc-aldric":
                c["statblock"] = dict(c["statblock"], shield_ac_bonus=0)
        return run_match(scen, party_driver=HeuristicTacticalDriver(r),
                         enemy_driver=HeuristicTacticalDriver(r), rules=r, seed=12)

    def test_exact_tie_resolves_the_same_way_on_every_python(self) -> None:
        intent = self._decide()
        self.assertEqual(intent["spell"], "fireball")
        self.assertEqual(intent["target_ids"], ["ghoul-3", "ghast-2", "ghoul-4", "mummy-1"])

    def test_same_choice_with_python_3_11_float_summation(self) -> None:
        # Without the fix this patch reproduces the 3.11 choice (Lightning Bolt) on any version.
        a, b, c = _py311_sums()
        with a, b, c:
            self.assertEqual(self._decide()["spell"], "fireball")

    def test_whole_match_is_unchanged_by_3_11_summation(self) -> None:
        plain = self._match()
        self.assertEqual((plain["winner"], plain["digest"]), ("enemy", PINNED_DIGEST))
        a, b, c = _py311_sums()
        with a, b, c:
            legacy = self._match()
        self.assertEqual((legacy["winner"], legacy["digest"]), ("enemy", PINNED_DIGEST))


if __name__ == "__main__":
    unittest.main()
