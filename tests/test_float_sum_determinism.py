"""#115: bench results must not depend on the Python version's float `sum()`.

Python 3.12 made built-in `sum()` of floats compensated (Neumaier), so it can round differently from 3.11's
left-to-right addition. In crypt-of-ghouls seed 12, round 5, the heuristic's Fireball (4 targets, one
fire-vulnerable) and Lightning Bolt (5 targets) both score exactly 140 x 0.78 = 109.2. On 3.11, plain `sum()` gave
Fireball 109.19999999999999, so Lightning Bolt won by one ulp and the match flipped from a loss to a win. Scoring now
uses `math.fsum` (correctly rounded on every version) and rounds the score before comparing, so a tie keeps the first
spell in evaluation order everywhere.
"""

from __future__ import annotations

import functools
import operator
import unittest
from unittest import mock

from srd2024.arena import HeuristicTacticalDriver, agents, dungeon, run_match
from srd2024.engine import combat
from srd2024.engine.store import RulesStore

# Re-pinned by #117: a heuristic turn in this match used to be cut short by the 6-intent cap because its moves
# counted. The Fireball tie-break and the enemy win are unchanged.
PINNED_DIGEST = "c6773d70808c2f550cf8c377e303567aa2a18788b6d0741d51eac8fdf37f8c37"


def _py311_sum(iterable, start=0):
    """Built-in sum() as CPython 3.11 computed floats: plain left-to-right addition."""
    return functools.reduce(operator.add, iterable, start)


class TestFloatSumDeterminism(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def _match(self) -> dict:
        r = self.rules
        return run_match("crypt-of-ghouls", party_driver=HeuristicTacticalDriver(r),
                         enemy_driver=HeuristicTacticalDriver(r), rules=r, seed=12)

    def test_exact_tie_resolves_the_same_way_on_every_python(self) -> None:
        t = self._match()
        lyra = [a for a in t["actions"] if a["actor_id"] == "pc-lyra" and a["round"] == 5
                and a["intent"]["type"] == "cast_spell"]
        self.assertEqual(lyra[0]["intent"]["spell"], "fireball")
        self.assertEqual((t["winner"], t["digest"]), ("enemy", PINNED_DIGEST))

    def test_same_result_with_python_3_11_float_summation(self) -> None:
        # Without the fix this patch reproduces the 3.11 result (Lightning Bolt, party win) on any version.
        with mock.patch.object(agents, "sum", _py311_sum, create=True), \
                mock.patch.object(combat, "sum", _py311_sum, create=True), \
                mock.patch.object(dungeon, "sum", _py311_sum, create=True):
            t = self._match()
        self.assertEqual((t["winner"], t["digest"]), ("enemy", PINNED_DIGEST))


if __name__ == "__main__":
    unittest.main()
