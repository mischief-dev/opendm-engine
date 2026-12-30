"""opendm COS-388 (Patrick's Sunken Bailey fight): Wren, a rogue with a shortbow, never shot. The
heuristic driver walked toward a melee target whenever none was within 5 ft, even one it couldn't
reach this turn (the turn ended with no attack), and only looked at its ranged weapons once in
melee. With a shot to take, it walks in only when that pays: (1) no enemy reachable this turn:
shoot; (2) the engine's route there leaves another enemy's reach (an Opportunity Attack): shoot;
(3) the melee blow scores no better than the shot (existing damage, mastery and target scoring; a
tie goes to the shot). Ranged attacks keep the engine's own disadvantage rules."""
from __future__ import annotations

import unittest
from typing import Any

from srd2024.arena.agents import HeuristicTacticalDriver
from srd2024.arena.runner import build_observation
from srd2024.engine.store import RulesStore
from test_m6_class_features import _compile_ok, _start


def _rogue(rules: RulesStore, weapons: list[str], mastery: list[str]) -> dict[str, Any]:
    return _compile_ok(rules, {
        "name": "Wren", "species": "human", "background": "criminal", "background_asi": {"dex": 2, "con": 1},
        "class": "rogue", "level": 2, "ability_method": "standard_array",
        "base_abilities": {"str": 8, "dex": 15, "con": 13, "int": 12, "wis": 14, "cha": 10},
        "origin_feat": "alert",
        "equipment": {"armor": "leather-armor", "shield": False, "weapons": weapons},
        "weapon_mastery_weapons": mastery,
        "skill_proficiencies": ["stealth", "acrobatics", "perception", "investigation"],
    })


class DriverRangedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()
        cls.wren = _rogue(cls.rules, ["shortsword", "dagger", "shortbow"], ["shortsword", "dagger"])

    def _decide(self, pc: dict[str, Any], foes: list[tuple[str, str, tuple[int, int]]], *,
                bounds: dict[str, int] | None = None, hp: dict[str, int] | None = None,
                focus: str | None = None) -> dict[str, Any]:
        st = _start(self.rules, [
            {"id": "pc", "side": "party", "statblock": pc, "position": {"x": 0, "y": 0}},
            *({"id": fid, "side": "enemy", "monster": mon, "position": {"x": x, "y": y}} for fid, mon, (x, y) in foes),
        ], init_rolls=[20, *([1] * len(foes))], bounds=bounds)
        for fid, n in (hp or {}).items():
            st["combatants"][fid]["hp"] = n
        if focus is not None:  # opendm writes it on her combatant; the observation carries it
            st["combatants"]["pc"]["focus_target_id"] = focus
        obs = build_observation(st, "pc", {"id": "e", "name": "", "description": ""}, {"party": [], "enemy": []},
                                [], {}, self.rules)
        self.last_obs = obs
        return HeuristicTacticalDriver(self.rules).decide(obs).intent

    def test_1_out_of_reach_this_turn_she_shoots_instead_of_walking_nowhere(self) -> None:
        intent = self._decide(self.wren, [("skel", "skeleton", (50, 0))])  # speed 30, bow 80 ft
        self.assertEqual((intent["type"], intent.get("weapon"), intent.get("target_id")), ("attack", "shortbow", "skel"))

    def test_2_a_walk_that_leaves_another_enemys_reach_is_a_shot_instead(self) -> None:
        # a two-row strip: the only way to the hurt skeleton runs past the zombie and out of its reach
        strip = {"min_x": 0, "max_x": 30, "min_y": 0, "max_y": 5}
        foes = [("skel", "skeleton", (25, 0)), ("zomb", "zombie", (10, 5))]
        intent = self._decide(self.wren, foes, bounds=strip, hp={"skel": 3})
        self.assertEqual((intent["type"], intent.get("weapon")), ("attack", "shortbow"), intent)
        # nothing to shoot or throw (a dagger is thrown): she walks in as before
        no_bow = _rogue(self.rules, ["shortsword"], ["shortsword", "dagger"])
        self.assertEqual(self._decide(no_bow, foes, bounds=strip, hp={"skel": 3})["type"], "move")

    def test_3_a_tie_goes_to_the_shot(self) -> None:
        both = _rogue(self.rules, ["shortsword", "shortbow"], ["shortsword", "shortbow"])  # Vex on both, d6 each
        intent = self._decide(both, [("skel", "skeleton", (25, 0))])
        self.assertEqual((intent["type"], intent.get("weapon")), ("attack", "shortbow"))

    def test_3_a_better_blow_still_closes_in(self) -> None:
        # Wren's own kit: the shortsword's Vex mastery outscores the plain shortbow at 25 ft
        self.assertEqual(self._decide(self.wren, [("skel", "skeleton", (25, 0))])["type"], "move")
        bow = _rogue(self.rules, ["rapier", "shortbow"], ["rapier", "dagger"])  # rapier d8 + Vex vs a d6 bow
        self.assertEqual(self._decide(bow, [("skel", "skeleton", (25, 0))])["type"], "move")

    def test_no_ranged_weapon_still_closes_in(self) -> None:
        no_bow = _rogue(self.rules, ["shortsword"], ["shortsword", "dagger"])
        for gap in (25, 50):
            with self.subTest(gap=gap):
                self.assertEqual(self._decide(no_bow, [("skel", "skeleton", (gap, 0))])["type"], "move")

    def test_in_melee_she_still_strikes(self) -> None:
        intent = self._decide(self.wren, [("skel", "skeleton", (5, 0))])
        self.assertEqual((intent["type"], intent.get("weapon")), ("attack", "shortsword"))


class DriverFocusTests(unittest.TestCase):
    """opendm COS-388 (10a): the target the player called ("target the archer first") ranks first
    among the targets her turn can legally reach; out of reach, the choice is as without it."""

    setUpClass = DriverRangedTests.__dict__["setUpClass"]
    _decide = DriverRangedTests._decide

    def test_a_called_target_in_reach_after_a_move_is_the_one_she_closes_on(self) -> None:
        foes = [("near", "skeleton", (10, 0)), ("far", "skeleton", (0, 20))]
        self.assertEqual(self._decide(self.wren, foes, hp={"near": 3})["to"], {"x": 5, "y": 0})  # the hurt one
        intent = self._decide(self.wren, foes, hp={"near": 3}, focus="far")
        self.assertEqual(intent, {"type": "move", "actor_id": "pc", "to": {"x": 0, "y": 15}})

    def test_a_called_target_out_of_reach_but_in_range_is_shot(self) -> None:
        foes = [("near", "skeleton", (25, 0)), ("archer", "skeleton", (0, 50))]
        self.assertEqual(self._decide(self.wren, foes, hp={"near": 3})["type"], "move")  # closes on the hurt one
        intent = self._decide(self.wren, foes, hp={"near": 3}, focus="archer")
        self.assertEqual((intent["type"], intent.get("weapon"), intent.get("target_id")),
                         ("attack", "shortbow", "archer"))

    def test_a_called_target_at_long_range_is_still_shot(self) -> None:
        foes = [("near", "skeleton", (25, 0)), ("archer", "skeleton", (0, 150))]  # past 80 ft, inside 320
        intent = self._decide(self.wren, foes, hp={"near": 3}, focus="archer")
        self.assertEqual((intent.get("weapon"), intent.get("target_id")), ("shortbow", "archer"))

    def test_a_called_target_out_of_reach_and_range_changes_nothing(self) -> None:
        foes = [("near", "skeleton", (25, 0)), ("archer", "skeleton", (0, 400))]  # past the bow's 320 ft
        self.assertEqual(self._decide(self.wren, foes, hp={"near": 3}, focus="archer"),
                         self._decide(self.wren, foes, hp={"near": 3}))
        blind = [("near", "skeleton", (25, 0))]
        self.assertEqual(self._decide(self.wren, blind, focus="ghost"), self._decide(self.wren, blind))  # unknown id


class FocusObservationTests(unittest.TestCase):
    setUpClass = DriverRangedTests.__dict__["setUpClass"]
    _decide = DriverRangedTests._decide

    def test_the_observation_carries_a_living_enemy_focus_only(self) -> None:
        foes = [("near", "skeleton", (25, 0)), ("archer", "skeleton", (0, 50))]
        self._decide(self.wren, foes, focus="archer")
        self.assertEqual(self.last_obs.get("focus_target_id"), "archer")
        self._decide(self.wren, foes, focus="ghost")  # not in the fight
        self.assertNotIn("focus_target_id", self.last_obs)
        self._decide(self.wren, foes, hp={"archer": 0}, focus="archer")  # dead
        self.assertNotIn("focus_target_id", self.last_obs)
        self._decide(self.wren, foes)
        self.assertNotIn("focus_target_id", self.last_obs)


if __name__ == "__main__":
    unittest.main()
