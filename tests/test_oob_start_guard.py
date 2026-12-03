"""A move that starts outside the battlefield bounds is refused the same way by every routing function.

States from opendm saves lamplighters-vault-talia-20261202-224349 (calls 61, 62) and -231109 (call 22):
the goblin stood in the guardroom (x 30..60) while the encounter's bounds were the gatehouse's
(x 5..20, y 25..40). Before this guard, with a hostile to route around there was no route anywhere,
and with none (Talia unconscious) the straight-line fast path let moves into the bounds.
"""
import unittest

from srd2024.engine.combat import (
    movement_path,
    movement_path_cost,
    path_blockers,
    reachable_grid_costs,
    start_out_of_bounds,
)

GATEHOUSE = {"min_x": 5, "max_x": 20, "min_y": 25, "max_y": 40}
GUARDROOM = {"min_x": 30, "max_x": 60, "min_y": 25, "max_y": 40}
GOBLIN = {"id": "goblin-a", "position": {"x": 30, "y": 30}, "size": "Small", "conditions": []}


def talia(pos, conditions):
    return {"id": "talia", "position": pos, "size": "Medium", "conditions": conditions}


class OutOfBoundsStart(unittest.TestCase):
    def assert_refused(self, start, bounds, blocked, zones):
        dests = [{"x": x, "y": y} for x in range(bounds["min_x"], bounds["max_x"] + 1, 5)
                 for y in range(bounds["min_y"], bounds["max_y"] + 1, 5)]
        for d in dests:
            cost, path, err = movement_path(start, d, bounds, None, max_cost=30, blocked=blocked, reach_zones=zones)
            self.assertIsNone(cost); self.assertIsNone(path)
            self.assertIn("outside battlefield bounds", err)
            self.assertIn("no move can start there", err)
            self.assertEqual(movement_path_cost(start, d, bounds, None, blocked=blocked), (None, err))
        self.assertEqual(reachable_grid_costs(start, 30, bounds, None, blocked=blocked), {})

    def test_224349_call_61_hostile_present(self):
        # Was: 'No route' to every square (the search box is the bounds, so it can't leave the start).
        t = talia({"x": 30, "y": 25}, [])
        self.assert_refused(GOBLIN["position"], GATEHOUSE, path_blockers(GOBLIN, [t]), [(t["position"], 5)])

    def test_224349_call_62_no_blocker(self):
        # Was: the straight-line fast path allowed moves into the bounds (16 squares at Chebyshev cost).
        t = talia({"x": 30, "y": 25}, [{"condition": "unconscious"}, {"condition": "prone"}])
        self.assertEqual(path_blockers(GOBLIN, [t]), set())
        self.assert_refused(GOBLIN["position"], GATEHOUSE, set(), [])

    def test_231109_call_22_guardroom_bounds_gatehouse_start(self):
        start = {"x": 20, "y": 30}
        t = talia({"x": 20, "y": 25}, [])
        self.assert_refused(start, GUARDROOM, path_blockers({"id": "g", "position": start, "size": "Small"}, [t]),
                            [(t["position"], 5)])

    def test_same_refusal_on_every_path(self):
        start = GOBLIN["position"]; d = {"x": 20, "y": 30}
        fast = movement_path(start, d, GATEHOUSE, None)[2]
        searched = movement_path(start, d, GATEHOUSE, {"difficult": [{"x": 15, "y": 30}]})[2]
        self.assertEqual(fast, searched)
        self.assertEqual(fast, start_out_of_bounds(start, GATEHOUSE))

    def test_inside_start_unchanged(self):
        self.assertIsNone(start_out_of_bounds({"x": 20, "y": 30}, GATEHOUSE))
        self.assertIsNone(start_out_of_bounds({"x": 999, "y": 999}, None))
        self.assertEqual(movement_path({"x": 20, "y": 40}, {"x": 5, "y": 25}, GATEHOUSE, None)[0], 15)
        self.assertEqual(reachable_grid_costs({"x": 20, "y": 30}, 0, GATEHOUSE, None), {(20, 30): 0})


if __name__ == "__main__":
    unittest.main()
