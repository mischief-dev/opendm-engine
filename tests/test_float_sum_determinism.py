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

from srd2024.arena import HeuristicTacticalDriver, agents, dungeon, run_match
from srd2024.engine import combat
from srd2024.engine.store import RulesStore

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tie_115_fireball_vs_lightning_obs.json"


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
        r = self.rules

        def match() -> dict:
            return run_match("crypt-of-ghouls", party_driver=HeuristicTacticalDriver(r),
                             enemy_driver=HeuristicTacticalDriver(r), rules=r, seed=12)

        plain = match()
        a, b, c = _py311_sums()
        with a, b, c:
            legacy = match()
        self.assertEqual((legacy["winner"], legacy["digest"]), (plain["winner"], plain["digest"]))


if __name__ == "__main__":
    unittest.main()
