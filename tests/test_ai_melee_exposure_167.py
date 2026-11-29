"""#167: a heuristic-tactical skirmisher (a Sneak Attack PC) doesn't walk into a melee square 3+ enemies can reach
when a safer option exists.

From Patrick's playtest (Deadly Undead room 1, seed 42): the rogue ran 20 ft into the gap in the enemy line on round 1,
ended its turn next to three enemies, and was dog-piled. Now the approach square is checked against
`MELEE_EXPOSURE_LIMIT`. If it's exposed, the rogue takes a reachable melee square fewer enemies can reach; failing that,
with a ranged attack available, it stays put and shoots. It still joins a fight an ally is already in (Patrick's
option (b)), which keeps the joint charge drawing fire off the casters. Front-liners keep closing (the bench showed the fighter
losing crypt-of-ghouls fights when it avoided exposure).
"""

from __future__ import annotations

import copy
import unittest
from typing import Any
from unittest import mock

from srd2024.arena import HeuristicTacticalDriver, build_observation, run_match
from srd2024.arena import agents
from srd2024.arena.agents import MELEE_EXPOSURE_LIMIT, _ally_engaged, _melee_threats, _safer_melee_square
from srd2024.arena.dungeon import build_room_scenario, init_party_carryover, load_dungeon
from srd2024.engine.combat import distance_ft, step
from srd2024.engine.store import RulesStore
from tests.helpers import REPO_ROOT

FIXTURE = REPO_ROOT / "tests" / "fixtures" / "deadly-undead-room1.dungeon.json"
ROGUE = "pc-rogue-4"


class TestMeleeExposure167(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()
        dungeon = load_dungeon(FIXTURE, cls.rules)
        cls.scenario = build_room_scenario(dungeon, 0, init_party_carryover(dungeon["party"], cls.rules))

    def _rogue_first_turn(self, seed: int) -> tuple[dict[str, int], list[dict[str, Any]], dict[str, Any]]:
        t = run_match(copy.deepcopy(self.scenario), party_driver=HeuristicTacticalDriver(self.rules),
                      enemy_driver=HeuristicTacticalDriver(self.rules), rules=self.rules, seed=seed)
        pos = t["initial_state"]["combatants"][ROGUE]["position"]
        acts = [a for a in t["actions"] if a["actor_id"] == ROGUE and a["round"] == 1]
        for a in acts:
            if a["intent"]["type"] == "move":
                pos = a["intent"]["to"]
        return pos, acts, t

    def test_rogue_does_not_end_round_one_next_to_three_enemies(self) -> None:
        for seed in (42, 1, 7):
            with self.subTest(seed=seed):
                pos, acts, t = self._rogue_first_turn(seed)
                enemies = [c for c in t["initial_state"]["combatants"].values() if c["side"] == "enemy"]
                adjacent = [e["id"] for e in enemies if distance_ft(pos, e["position"]) <= 5]
                self.assertLess(len(adjacent), MELEE_EXPOSURE_LIMIT, (pos, adjacent))
                self.assertTrue(any(a["intent"]["type"] == "attack" for a in acts), "it still attacks")

    def test_seed_42_falls_back_to_the_shortbow(self) -> None:
        pos, acts, _ = self._rogue_first_turn(42)
        self.assertEqual(pos, {"x": 5, "y": 5}, "every melee square in reach is exposed: it doesn't advance")
        self.assertEqual([a["intent"].get("weapon") for a in acts if a["intent"]["type"] == "attack"], ["shortbow"])

    def _rogue_obs(self, mutate=None) -> dict[str, Any]:
        st = step(None, {"type": "start_encounter", "seed": 42, "combatants": copy.deepcopy(self.scenario["combatants"])},
                  self.rules)["state"]
        st["active_index"] = st["turn_order"].index(ROGUE)
        if mutate:
            mutate(st)
        return build_observation(st, ROGUE, self.scenario, {}, [], {}, self.rules)

    def test_rogue_joins_a_fight_an_ally_is_already_in(self) -> None:
        """Patrick's option (b): exposed or not, the rogue joins melee with an enemy an ally is already next to."""
        tgt = {"id": "g", "position": {"x": 30, "y": 15}}
        self.assertTrue(_ally_engaged(tgt, [{"id": "a", "position": {"x": 25, "y": 10}}]))
        self.assertFalse(_ally_engaged(tgt, [{"id": "a", "position": {"x": 10, "y": 10}}]))

        obs = self._rogue_obs()
        alone = HeuristicTacticalDriver(self.rules).decide(obs)
        if alone.intent["type"] == "move":
            self.assertLess(len(_melee_threats(alone.intent["to"], obs["enemies"], obs.get("terrain"))),
                            MELEE_EXPOSURE_LIMIT, "alone, it avoids an exposed square")

        # Which square and target would it charge, ignoring exposure?
        with mock.patch.object(agents, "MELEE_EXPOSURE_LIMIT", 99):
            charge = HeuristicTacticalDriver(self.rules).decide(self._rogue_obs())
        self.assertEqual(charge.intent["type"], "move")
        dest = charge.intent["to"]
        name = charge.rationale.removeprefix("Closing to melee reach of ").rstrip(".")

        def fighter_engages(st: dict[str, Any]) -> None:
            target = next(c for c in st["combatants"].values() if c["name"] == name)
            taken = {(c["position"]["x"], c["position"]["y"]) for c in st["combatants"].values()}
            tx, ty = target["position"]["x"], target["position"]["y"]
            spot = next((tx + dx, ty + dy) for dx in (-5, 0, 5) for dy in (-5, 0, 5)
                        if (tx + dx, ty + dy) not in taken and (tx + dx, ty + dy) != (dest["x"], dest["y"])
                        and (dx, dy) != (0, 0))
            st["combatants"]["pc-fighter"]["position"] = {"x": spot[0], "y": spot[1]}

        engaged_obs = self._rogue_obs(fighter_engages)
        self.assertGreaterEqual(len(_melee_threats(dest, engaged_obs["enemies"], None)), MELEE_EXPOSURE_LIMIT,
                                "the charge square is exposed")
        joined = HeuristicTacticalDriver(self.rules).decide(engaged_obs)
        self.assertEqual(joined.intent, charge.intent, "with the fighter engaged, it takes the charge square anyway")

    def test_front_liners_keep_closing(self) -> None:
        """The fighter still steps up to its priority target, exposed or not (the bench showed it loses fights)."""
        t = run_match(copy.deepcopy(self.scenario), party_driver=HeuristicTacticalDriver(self.rules),
                      enemy_driver=HeuristicTacticalDriver(self.rules), rules=self.rules, seed=42)
        moves = [a for a in t["actions"] if a["actor_id"] == "pc-fighter" and a["intent"]["type"] == "move"]
        self.assertTrue(moves)
        self.assertTrue(all("fewer than" not in (a.get("rationale") or "") for a in moves))

    def test_safer_square_ranking(self) -> None:
        def e(cid: str, x: int, y: int) -> dict[str, Any]:
            return {"id": cid, "name": cid, "position": {"x": x, "y": y}, "conditions": []}

        # Three goblins in a column at x=20; one stray at (20, 40). A square at x=15 next to the column touches 2-3 of
        # them; (15, 40) touches only the stray, and an ally already flanks it from (25, 40).
        enemies = [e("g1", 20, 0), e("g2", 20, 5), e("g3", 20, 10), e("stray", 20, 40)]
        ally = {"id": "a", "position": {"x": 25, "y": 40}}
        self.assertEqual(len(_melee_threats({"x": 15, "y": 5}, enemies, None)), 3)
        got = _safer_melee_square({"x": 0, "y": 20}, 30, enemies, [ally], lambda t: 0.0,
                                  occupied=set(), bounds={"min_x": 0, "min_y": 0, "max_x": 60, "max_y": 60},
                                  terrain=None, is_prone=False)
        self.assertIsNotNone(got)
        sq, tgt = got
        self.assertEqual(tgt["id"], "stray")
        self.assertLess(len(_melee_threats(sq, enemies, None)), MELEE_EXPOSURE_LIMIT)
        # Incapacitated enemies don't count as threats.
        enemies[1]["conditions"] = ["paralyzed"]
        self.assertEqual(len(_melee_threats({"x": 15, "y": 5}, enemies, None)), 2)


if __name__ == "__main__":
    unittest.main()
