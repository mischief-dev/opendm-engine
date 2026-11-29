"""#130: after Dash, the heuristic spends the extra movement instead of ending the turn.

Monsters Dashed and then hit "Monster action spent; ending turn." (32 of 32 in offline sims). Casters in the PC branch
did the same through "Turn resources exhausted". The Dash's movement is now spent closing on the nearest opponent.
"""

from __future__ import annotations

import collections
import unittest
from typing import Any

from srd2024.arena import HeuristicTacticalDriver, replay_match, run_match
from srd2024.engine.store import RulesStore

SCENARIOS = ("goblin-ambush", "crypt-of-ghouls", "wyrmling-lair", "ruined-keep")


def _dash_turns(t: dict[str, Any]) -> list[list[dict[str, Any]]]:
    turns: dict[tuple[int, str], list[dict[str, Any]]] = collections.defaultdict(list)
    for a in t["actions"]:
        turns[(a["turn_index"], a["actor_id"])].append(a)
    return [acts for acts in turns.values() if any(a["intent"]["type"] == "dash" for a in acts)]


class TestDashThenMove(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()
        cls.matches = []
        r = cls.rules
        for scen in SCENARIOS:
            for seed in range(1, 11):
                cls.matches.append(run_match(scen, party_driver=HeuristicTacticalDriver(r),
                                             enemy_driver=HeuristicTacticalDriver(r), rules=r, seed=seed))

    def test_no_heuristic_dash_turn_ends_without_moving(self) -> None:
        dashes = wasted = 0
        for t in self.matches:
            for acts in _dash_turns(t):
                dashes += 1
                kinds = [a["intent"]["type"] for a in acts]
                if "move" not in kinds[kinds.index("dash") + 1:]:
                    wasted += 1
        self.assertGreater(dashes, 0)
        self.assertEqual(wasted, 0)

    def test_monster_spends_the_dash_movement_and_replay_holds(self) -> None:
        seen = None
        for t in self.matches:
            for acts in _dash_turns(t):
                if acts[0]["side"] == "enemy":
                    seen = (t, acts)
                    break
            if seen:
                break
        self.assertIsNotNone(seen, "some heuristic monster Dashes in these scenarios")
        t, acts = seen
        kinds = [a["intent"]["type"] for a in acts]
        after = acts[kinds.index("dash") + 1]
        self.assertEqual(after["intent"]["type"], "move")
        self.assertTrue(after["first_attempt_legal"])
        self.assertIn("Dash movement", after["rationale"])
        self.assertTrue(replay_match(t, self.rules)["deterministic_match"])

    def test_no_new_violations(self) -> None:
        self.assertEqual(sum(len(t["violations"]) for t in self.matches), 0)


if __name__ == "__main__":
    unittest.main()
