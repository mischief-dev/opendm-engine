"""Route-aware movement cost and Opportunity Attacks along the route.

Regression for the Jev tactician replay (opendm save 065228, turn 4, calls 4 and 5): a goblin at
(20,40) moving to (5,25) with Talia at (10,30) was charged 15 ft (straight line through her square).
The real route goes around her and costs 20 ft. SRD 5.2 (Moving Around Other Creatures): you can
move through an ally's, an Incapacitated creature's, a Tiny creature's, or a creature two or more
sizes larger or smaller than you's space; not another hostile's. Leaving a hostile's reach at any
step of the route provokes an Opportunity Attack.
"""

from __future__ import annotations

import unittest
from typing import Any

from srd2024.arena.agents import _occupied_squares
from srd2024.engine.combat import movement_path, movement_path_cost, path_blockers, reachable_grid_costs, step
from srd2024.engine.store import RulesStore

from tests.test_stage4_engine_hardening import _make_fighter, _start

GATEHOUSE = {"min_x": 5, "max_x": 20, "min_y": 25, "max_y": 40}


class TestRouteCost(unittest.TestCase):
    def test_065228_goblin_to_5_25_routes_around_talia(self) -> None:
        start, dest = {"x": 20, "y": 40}, {"x": 5, "y": 25}
        self.assertEqual(movement_path_cost(start, dest, GATEHOUSE, None), (15, None), "no blockers: unchanged")
        cost, err = movement_path_cost(start, dest, GATEHOUSE, None, blocked={(10, 30)})
        self.assertEqual((cost, err), (20, None))
        _c, path, _e = movement_path(start, dest, GATEHOUSE, None, blocked={(10, 30)})
        self.assertNotIn({"x": 10, "y": 30}, path)
        self.assertEqual((path[0], path[-1]), (start, dest))

    def test_squares_reachable_only_around_a_hostile(self) -> None:
        reach = reachable_grid_costs({"x": 20, "y": 40}, 15, GATEHOUSE, None, blocked={(10, 30)})
        self.assertNotIn((5, 25), reach, "20 ft away by route: out of a 15 ft budget")
        self.assertNotIn((10, 30), reach)
        self.assertEqual(reach[(15, 35)], 5)

    def test_hostile_destination_and_sealed_route_are_unreachable(self) -> None:
        cost, err = movement_path_cost({"x": 0, "y": 0}, {"x": 5, "y": 0}, None, None, blocked={(5, 0)})
        self.assertIsNone(cost)
        self.assertIn("occupied by a hostile", err)
        corridor = {"min_x": 0, "max_x": 30, "min_y": 0, "max_y": 0}
        cost, err = movement_path_cost({"x": 0, "y": 0}, {"x": 20, "y": 0}, corridor, None, blocked={(10, 0)})
        self.assertIsNone(cost)
        self.assertIn("No route", err)

    def test_difficult_terrain_and_prone_still_apply_on_the_route(self) -> None:
        terrain = {"difficult_terrain": [{"x": 15, "y": 35}]}
        cost, _ = movement_path_cost({"x": 20, "y": 40}, {"x": 10, "y": 35}, GATEHOUSE, terrain, blocked={(10, 30)})
        self.assertEqual(cost, 10, "goes round the difficult square at equal cost")
        cost, _ = movement_path_cost({"x": 20, "y": 40}, {"x": 5, "y": 25}, GATEHOUSE, None, is_prone=True, blocked={(10, 30)})
        self.assertEqual(cost, 40)

    def test_equal_cost_route_avoids_leaving_reach(self) -> None:
        zone = [({"x": 10, "y": 10}, 5)]
        cost, path, _ = movement_path({"x": 0, "y": 5}, {"x": 20, "y": 5}, None, None, reach_zones=zone)
        self.assertEqual(cost, 20)
        self.assertTrue(all(max(abs(p["x"] - 10), abs(p["y"] - 10)) > 5 for p in path[1:-1]), path)


class TestPathBlockers(unittest.TestCase):
    def test_who_blocks(self) -> None:
        me = {"id": "g", "side": "enemy", "size": "Small", "position": {"x": 0, "y": 0}}
        others = [
            {"id": "pc", "side": "party", "size": "Medium", "alive": True, "position": {"x": 5, "y": 0}},
            {"id": "ally", "side": "enemy", "size": "Small", "alive": True, "position": {"x": 10, "y": 0}},
            {"id": "big", "side": "party", "size": "Large", "alive": True, "position": {"x": 15, "y": 0}},
            {"id": "peer", "side": "party", "size": "Small", "alive": True, "position": {"x": 40, "y": 0}},
            {"id": "huge", "side": "party", "size": "Huge", "alive": True, "position": {"x": 20, "y": 0}},
            {"id": "tiny", "side": "party", "size": "Tiny", "alive": True, "position": {"x": 25, "y": 0}},
            {"id": "out", "side": "party", "size": "Medium", "alive": True, "position": {"x": 30, "y": 0},
             "conditions": ["unconscious"]},
            {"id": "dead", "side": "party", "size": "Medium", "alive": False, "position": {"x": 35, "y": 0}},
        ]
        # Medium (1 size apart) and Small (same size) hostiles block; Large and Huge (2+ sizes) don't.
        self.assertEqual(path_blockers(me, others), {(5, 0), (40, 0)})
        # Engine state stores conditions as {"condition": slug, ...}: a 0-HP PC is Unconscious, passable.
        downed = {"id": "pc2", "side": "party", "size": "Medium", "alive": True, "position": {"x": 45, "y": 0},
                  "conditions": [{"condition": "unconscious", "source_id": "g"}, {"condition": "prone"}]}
        self.assertEqual(path_blockers(me, [downed]), set())
        # Observation enemies carry no side: all treated as hostile.
        obs_enemies = [{"id": "talia", "size": "Medium", "alive": True, "position": {"x": 10, "y": 30}}]
        self.assertEqual(path_blockers(me, obs_enemies), {(10, 30)})

    def test_occupied_squares_carry_hostile_route_blockers(self) -> None:
        obs = {
            "self": {"id": "goblin-a", "side": "enemy", "size": "Small", "position": {"x": 20, "y": 40}},
            "allies": [{"id": "goblin-b", "alive": True, "position": {"x": 20, "y": 35}}],
            "enemies": [{"id": "talia", "size": "Medium", "alive": True, "position": {"x": 10, "y": 30}}],
        }
        occ = _occupied_squares(obs)
        self.assertEqual(set(occ), {(4, 7), (2, 6)})
        self.assertEqual(set(occ.hostile_ft), {(10, 30)})


class TestEngineMoves(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()
        cls.fighter = _make_fighter(cls.rules, name="Bram", level=5, weapons=["longsword"], mastery_weapons=["longsword"])

    def _state(self, pc_pos: dict[str, int], gob_pos: dict[str, int], bounds: dict[str, int] | None) -> dict[str, Any]:
        st = _start(
            self.rules,
            [
                {"id": "pc", "side": "party", "statblock": self.fighter, "position": pc_pos},
                {"id": "gob", "side": "enemy", "monster": "goblin-warrior", "position": gob_pos},
            ],
        )
        st["combatants"]["pc"]["hp"] = st["combatants"]["pc"]["hp_max"] = 60
        if bounds:
            st["bounds"] = bounds
        return st

    def test_move_cost_is_the_route_cost(self) -> None:
        # Mirror of 065228: mover at (20,40), hostile at (10,30); (5,25) is 15 ft straight, 20 ft by route.
        st = self._state({"x": 20, "y": 40}, {"x": 10, "y": 30}, GATEHOUSE)
        st["combatants"]["pc"]["movement_remaining_ft"] = 15
        res = step(st, {"type": "move", "actor_id": "pc", "to": {"x": 5, "y": 25}}, self.rules)
        self.assertEqual(res["status"], "invalid_intent", res.get("error"))
        self.assertIn("need 20 ft", res["error"])
        st["combatants"]["pc"]["movement_remaining_ft"] = 30
        res = step(st, {"type": "move", "actor_id": "pc", "to": {"x": 5, "y": 25}}, self.rules, roll_overrides=[1, 1])
        self.assertEqual(res["status"], "ok", res.get("error"))
        pc = res["state"]["combatants"]["pc"]
        self.assertEqual((pc["position"], pc["movement_remaining_ft"]), ({"x": 5, "y": 25}, 10))

    def test_route_that_enters_and_leaves_reach_provokes(self) -> None:
        # Two-row strip; the goblin blocks (10,0), so every route to (20,0) passes through its reach
        # and leaves it. Start and end are both 10 ft away, so the old from/to check saw no OA.
        strip = {"min_x": 0, "max_x": 30, "min_y": 0, "max_y": 5}
        st = self._state({"x": 0, "y": 0}, {"x": 10, "y": 0}, strip)
        res = step(st, {"type": "move", "actor_id": "pc", "to": {"x": 20, "y": 0}}, self.rules, roll_overrides=[2, 1])
        self.assertEqual(res["status"], "ok", res.get("error"))
        oa = [e for e in res["events"] if e["type"] == "opportunity_attack"]
        self.assertEqual([(e["actor_id"], e["target_id"]) for e in oa], [("gob", "pc")])
        self.assertIn("attack_roll", [e["type"] for e in res["events"]], "the attack is actually rolled")
        self.assertEqual(res["state"]["combatants"]["pc"]["position"], {"x": 20, "y": 0})

    def test_mover_dropped_mid_route_stops_where_it_left_reach(self) -> None:
        strip = {"min_x": 0, "max_x": 30, "min_y": 0, "max_y": 5}
        st = self._state({"x": 0, "y": 0}, {"x": 10, "y": 0}, strip)
        st["combatants"]["pc"]["hp"] = 1
        res = step(st, {"type": "move", "actor_id": "pc", "to": {"x": 20, "y": 0}}, self.rules, roll_overrides=[19, 6, 6])
        self.assertEqual(res["status"], "ok", res.get("error"))
        pc = res["state"]["combatants"]["pc"]
        self.assertEqual(pc["hp"], 0)
        self.assertEqual(pc["position"]["x"], 15, "left the goblin's reach from x=15")
        moved = [e for e in res["events"] if e["type"] == "moved"]
        self.assertEqual(len(moved), 1)
        self.assertEqual((moved[0]["to_pos"], moved[0]["provokes_oa"]), (pc["position"], False))

    def test_detour_around_reach_is_free_when_it_costs_nothing_extra(self) -> None:
        st = self._state({"x": 0, "y": 5}, {"x": 10, "y": 10}, {"min_x": 0, "max_x": 30, "min_y": 0, "max_y": 20})
        res = step(st, {"type": "move", "actor_id": "pc", "to": {"x": 20, "y": 5}}, self.rules)
        self.assertEqual(res["status"], "ok", res.get("error"))
        self.assertNotIn("opportunity_attack", [e["type"] for e in res["events"]])

    def test_leaving_reach_directly_still_provokes(self) -> None:
        st = self._state({"x": 0, "y": 0}, {"x": 5, "y": 0}, None)
        res = step(st, {"type": "move", "actor_id": "pc", "to": {"x": -10, "y": 0}}, self.rules, roll_overrides=[2, 1])
        self.assertEqual([e["type"] for e in res["events"]].count("opportunity_attack"), 1)


if __name__ == "__main__":
    unittest.main()
