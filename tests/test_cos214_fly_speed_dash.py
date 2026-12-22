"""opendm CoS 8072 (COS-214): a flier moves at its fly speed, and a Dash before moving isn't lost.

Live playtest (Sunken Bell-Tower): Stirges (walk 10 ft, fly 40 ft) got 10 ft of movement and kept
Dashing instead of flying in to attack. The monster's speed read only `walk_ft`. And `move` clamped
what was left to the actor's speed, so the movement a Dash added before moving was thrown away.
"""

from __future__ import annotations

import unittest
from typing import Any

from srd2024.arena.builder import _monster_speed_ft
from srd2024.engine.combat import monster_speed_ft, step
from srd2024.engine.store import RulesStore


def _at(cid: str, side: str, monster: str, x: int) -> dict[str, Any]:
    return {"id": cid, "side": side, "monster": monster, "position": {"x": x, "y": 0}}


class TestMonsterSpeed(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def _start(self, first: dict[str, Any], other: dict[str, Any]) -> dict[str, Any]:
        res = step(None, {"type": "start_encounter", "seed": 3, "combatants": [first, other]}, self.rules,
                   roll_overrides=[20, 1])
        self.assertEqual(res["status"], "ok", res.get("error"))
        st = res["state"]
        self.assertEqual(st["turn_order"][st["active_index"]], first["id"])
        return st

    def test_the_stirge_record_is_walk_10_fly_40(self) -> None:
        sp = self.rules.get_monster("stirge")["speed"]
        self.assertEqual((sp["walk_ft"], sp["fly_ft"]), (10, 40))

    def test_a_stirge_moves_at_its_fly_speed(self) -> None:
        st = self._start(_at("st", "enemy", "stirge", 0), _at("pc", "party", "commoner", 40))
        self.assertEqual(st["combatants"]["st"]["speed_ft"], 40)
        self.assertEqual(st["combatants"]["st"]["movement_remaining_ft"], 40)

    def test_a_stirge_closes_35_ft_and_bites_on_its_first_turn(self) -> None:
        st = self._start(_at("st", "enemy", "stirge", 0), _at("pc", "party", "commoner", 40))
        res = step(st, {"type": "move", "actor_id": "st", "to": {"x": 35, "y": 0}}, self.rules)
        self.assertEqual(res["status"], "ok", res.get("error"))
        self.assertEqual(res["state"]["combatants"]["st"]["position"], {"x": 35, "y": 0})
        self.assertEqual(res["state"]["combatants"]["st"]["movement_remaining_ft"], 5)
        res = step(res["state"], {"type": "attack", "actor_id": "st", "action": "Proboscis", "target_ids": ["pc"]},
                   self.rules, roll_overrides=[18, 3, 3])
        self.assertEqual(res["status"], "ok", res.get("error"))
        self.assertIn("attack_roll", [e["type"] for e in res["events"]])

    def test_every_srd_flier_moves_at_least_its_fly_speed(self) -> None:
        monsters = self.rules.data["monsters"]
        fliers = 0
        for slug, m in (monsters.items() if isinstance(monsters, dict) else enumerate(monsters)):
            sp = m.get("speed") or {}
            walk, fly = int(sp.get("walk_ft") or 0), int(sp.get("fly_ft") or 0)
            if fly > walk:
                fliers += 1
            self.assertEqual(monster_speed_ft(sp), max(walk, fly), slug)  # never swim, climb or burrow
        self.assertGreater(fliers, 20)
        for slug in ("stirge", "giant-wasp", "bat", "owl", "imp"):
            sp = self.rules.get_monster(slug)["speed"]
            self.assertEqual(monster_speed_ft(sp), max(int(sp["walk_ft"]), int(sp["fly_ft"])), slug)

    def test_swim_does_not_override_walk_on_land(self) -> None:
        self.assertEqual(monster_speed_ft({"walk_ft": 30, "swim_ft": 40}), 30)
        self.assertEqual(monster_speed_ft({"walk_ft": 30, "swim_ft": 40, "fly_ft": 0, "climb_ft": 40}), 30)
        croc = self.rules.get_monster("crocodile")["speed"]  # walk 20, swim 30
        self.assertEqual(monster_speed_ft(croc), 20)
        st = self._start(_at("cr", "enemy", "crocodile", 0), _at("pc", "party", "commoner", 40))
        self.assertEqual(st["combatants"]["cr"]["speed_ft"], 20)

    def test_speed_record_shapes(self) -> None:
        self.assertEqual(monster_speed_ft({"walk": 10, "fly": 40}), 40)
        self.assertEqual(monster_speed_ft({"walk": "10 ft.", "fly": "40 ft."}), 40)
        self.assertEqual(monster_speed_ft({"walk_ft": 0, "fly_ft": 0, "swim_ft": 40}), 40)  # nothing else: swim
        self.assertEqual(monster_speed_ft({"hover": True}), 0)  # the caller's default applies
        self.assertEqual(_monster_speed_ft({"speed": {"walk_ft": 10, "fly_ft": 40}}), 40)  # the arena catalog too


class TestDashBeforeMoving(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def _start(self) -> dict[str, Any]:
        res = step(None, {"type": "start_encounter", "seed": 3,
                          "combatants": [_at("a", "party", "commoner", 0), _at("b", "enemy", "commoner", 100)]},
                   self.rules, roll_overrides=[20, 1])
        self.assertEqual(res["status"], "ok", res.get("error"))
        return res["state"]

    def test_dash_then_move_spends_twice_the_speed(self) -> None:
        st = self._start()
        speed = st["combatants"]["a"]["speed_ft"]
        self.assertEqual(speed, 30)
        res = step(st, {"type": "dash", "actor_id": "a"}, self.rules)
        self.assertEqual(res["status"], "ok", res.get("error"))
        self.assertEqual(res["state"]["combatants"]["a"]["movement_remaining_ft"], 2 * speed)
        res = step(res["state"], {"type": "move", "actor_id": "a", "to": {"x": 2 * speed, "y": 0}}, self.rules)
        self.assertEqual(res["status"], "ok", res.get("error"))
        self.assertEqual(res["state"]["combatants"]["a"]["position"], {"x": 2 * speed, "y": 0})
        self.assertEqual(res["state"]["combatants"]["a"]["movement_remaining_ft"], 0)

    def test_dash_then_two_moves_keep_the_rest(self) -> None:
        st = step(self._start(), {"type": "dash", "actor_id": "a"}, self.rules)["state"]
        res = step(st, {"type": "move", "actor_id": "a", "to": {"x": 20, "y": 0}}, self.rules)
        self.assertEqual(res["state"]["combatants"]["a"]["movement_remaining_ft"], 40)
        res = step(res["state"], {"type": "move", "actor_id": "a", "to": {"x": 60, "y": 0}}, self.rules)
        self.assertEqual(res["status"], "ok", res.get("error"))
        self.assertEqual(res["state"]["combatants"]["a"]["movement_remaining_ft"], 0)

    def test_no_more_than_was_granted(self) -> None:
        st = step(self._start(), {"type": "dash", "actor_id": "a"}, self.rules)["state"]
        res = step(st, {"type": "move", "actor_id": "a", "to": {"x": 65, "y": 0}}, self.rules)
        self.assertEqual(res["status"], "invalid_intent")
        res = step(self._start(), {"type": "move", "actor_id": "a", "to": {"x": 35, "y": 0}}, self.rules)
        self.assertEqual(res["status"], "invalid_intent")  # no Dash: speed only


if __name__ == "__main__":
    unittest.main()
