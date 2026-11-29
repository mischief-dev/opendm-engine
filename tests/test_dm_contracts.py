"""I1 (#222): the DM contracts and module format v1 are well-formed, and the fixture module validates."""

from __future__ import annotations

import copy
import json
import random
import typing
import unittest

from srd2024.dm import contracts as C
from srd2024.dm import module as M


class ContractsTests(unittest.TestCase):
    def test_hook_vocabulary_is_the_frozen_list(self) -> None:
        self.assertEqual(
            C.HOOK_TYPES,
            (
                "scene_enter",
                "encounter_start",
                "secret_revealed",
                "object_used",
                "arc_stage_changed",
                "choice_prompt",
                "resolution",
                "retreat",
                "party_status",
            ),
        )

    def test_tile_ids_round_trip_and_snap_to_the_grid(self) -> None:
        self.assertEqual(C.tile_id({"x": 15, "y": 10}), "15,10")
        self.assertEqual(C.tile_id({"x": 17, "y": 14}), "15,10")
        self.assertEqual(C.tile_id({"x": -3, "y": 0}), "-5,0")
        self.assertEqual(C.parse_tile_id("15,10"), {"x": 15, "y": 10})
        for bad in ("15", "a,b", "3,5", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                C.parse_tile_id(bad)

    def test_every_contract_type_resolves(self) -> None:
        # get_type_hints fails on a dangling forward reference, so this catches typos.
        for name in dir(C):
            obj = getattr(C, name)
            if isinstance(obj, type) and issubclass(obj, dict) and hasattr(obj, "__annotations__"):
                with self.subTest(type=name):
                    typing.get_type_hints(obj)

    def test_rejection_reasons_cover_the_spec(self) -> None:
        reasons = set(typing.get_args(C.ObjectRejectionReason))
        for r in ("out_of_reach", "locked", "missing_tool", "insufficient_actions", "barred", "not_visible", "unknown_object"):
            self.assertIn(r, reasons)

    def test_v1_light_level_and_narrator_modes(self) -> None:
        self.assertEqual(set(typing.get_args(C.NarratorMode)), {"off", "template", "gemini"})
        self.assertEqual(set(typing.get_args(C.TileVisibility)), {"hidden", "remembered", "visible"})


class FixtureModuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = M.load_fixture()

    def test_fixture_validates_and_gets_defaults(self) -> None:
        self.assertEqual(M.validate_module(json.loads(M.FIXTURE_MODULE.read_text(encoding="utf-8"))), [])
        self.assertTrue(self.mod["settings"]["shared_memory"])
        self.assertEqual(self.mod["settings"]["sight_range_ft"], 120)

    def test_fixture_is_original(self) -> None:
        text = M.FIXTURE_MODULE.read_text(encoding="utf-8").lower()
        for banned in ("winter", "daughter"):
            self.assertNotIn(banned, text)

    def test_prefabs_compile(self) -> None:
        from srd2024.engine.character import compile_character
        from srd2024.engine.store import RulesStore

        rules = RulesStore()
        for pf in self.mod["prefabs"]:
            with self.subTest(prefab=pf["id"]):
                out = compile_character(pf["spec"], rules)
                self.assertIsInstance(out, dict)

    def test_cast_monsters_exist(self) -> None:
        from srd2024.engine.store import RulesStore

        rules = RulesStore()
        for c in self.mod["cast"]:
            with self.subTest(cast=c["id"]):
                self.assertIsNotNone(rules.get_monster(c["monster"]))

    def test_closed_doors_are_walls_for_the_engine(self) -> None:
        door = next(o for o in self.mod["objects"] if o["id"] == "door-guard")
        cell = [door["pos"]["x"], door["pos"]["y"]]
        self.assertIn(cell, M.engine_terrain(self.mod)["walls"])
        self.assertNotIn(cell, M.engine_terrain(self.mod, {"door-guard": "open"})["walls"])
        self.assertNotIn(cell, self.mod["map"]["walls"])

    def test_rooms_doors_and_line_of_sight(self) -> None:
        from srd2024.engine.combat import has_line_of_sight

        self.assertEqual(M.room_of(self.mod, {"x": 10, "y": 30}), "gatehouse")
        self.assertIsNone(M.room_of(self.mod, {"x": 25, "y": 30}))  # the doorway
        a, b = {"x": 20, "y": 30}, {"x": 30, "y": 30}
        self.assertFalse(has_line_of_sight(a, b, M.engine_terrain(self.mod)))
        self.assertTrue(has_line_of_sight(a, b, M.engine_terrain(self.mod, {"door-guard": "open"})))

    def test_load_module_returns_a_copy(self) -> None:
        raw = json.loads(M.FIXTURE_MODULE.read_text(encoding="utf-8"))
        loaded = M.load_module(raw)
        loaded["rooms"].clear()
        self.assertTrue(raw["rooms"])


class ValidatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.raw = json.loads(M.FIXTURE_MODULE.read_text(encoding="utf-8"))

    def _obj(self, oid: str) -> dict:
        return next(o for o in self.raw["objects"] if o["id"] == oid)

    def assertProblem(self, needle: str) -> None:
        problems = M.validate_module(self.raw)
        self.assertTrue(any(needle in p for p in problems), problems)
        with self.assertRaises(M.ModuleError):
            M.load_module(self.raw)

    def test_link_to_a_missing_object(self) -> None:
        self._obj("lever-01")["actions"][0]["on_success"]["links"][0]["object_id"] = "nope"
        self.assertProblem("does not name an object")

    def test_missing_secret_and_item(self) -> None:
        self._obj("chest-01")["actions"][0]["on_success"]["reveal_secrets"] = ["ghost"]
        self._obj("chest-01")["actions"][0]["on_success"]["give_items"] = ["ghost-item"]
        problems = M.validate_module(self.raw)
        self.assertTrue(any("'ghost' does not exist" in p for p in problems), problems)
        self.assertTrue(any("'ghost-item' does not exist" in p for p in problems), problems)

    def test_unreachable_action(self) -> None:
        lever = self._obj("lever-01")
        lever["states"].append({"id": "melted"})
        lever["actions"].append({"id": "lick", "from_states": ["melted"], "resolve": "auto"})
        self.assertProblem("can never run")

    def test_state_reached_only_through_a_link_counts_as_reachable(self) -> None:
        # vault-door's pick/bash/force need "locked", which only the lever's link produces.
        self.assertEqual(M.validate_module(self.raw), [])

    def test_object_on_a_wall_and_out_of_bounds(self) -> None:
        self._obj("chest-01")["pos"] = {"x": 0, "y": 0}
        self.assertProblem("is on a wall")
        self._obj("chest-01")["pos"] = {"x": 500, "y": 5}
        self.assertProblem("outside map.bounds")

    def test_reserved_object_kinds_are_refused_in_v1(self) -> None:
        self._obj("chest-01")["kind"] = "trap"
        self.assertProblem("reserved")

    def test_damage_action_needs_hp_and_a_break_state(self) -> None:
        del self._obj("vault-door")["hp"]
        self.assertProblem("needs objects.vault-door.hp")

    def test_damage_dice_must_parse(self) -> None:
        bash = next(a for a in self._obj("vault-door")["actions"] if a["id"] == "bash")
        bash["damage"]["dice"] = "banana"
        self.assertProblem("damage.dice")

    def test_give_items_needs_contents(self) -> None:
        del self._obj("chest-01")["contents"]
        self.assertProblem("is not in objects.chest-01.contents")

    def test_links_must_be_a_list(self) -> None:
        self._obj("lever-01")["actions"][0]["on_success"]["links"] = "vault-door"
        self.assertProblem("links must be a list")

    def test_choice_option_names_a_missing_resolution(self) -> None:
        self.raw["choices"][0]["options"][0]["resolution"] = "nowhere"
        self.assertProblem("is not a resolution")

    def test_start_needs_a_spot_per_seat(self) -> None:
        self.raw["start"]["positions"] = self.raw["start"]["positions"][:1]
        self.assertProblem("one spot per party seat")

    def test_overlapping_rooms(self) -> None:
        self.raw["rooms"][1]["area"].append([5, 25, 10, 30])
        self.assertProblem("overlaps")

    def test_fuzzed_modules_never_raise(self) -> None:
        rng = random.Random(222)
        junk = [None, 0, -5, 3, "", "x" * 5000, [], {}, [1, 2], {"x": 1}, True, 1.5]

        def mutate(node, depth=0):
            if isinstance(node, dict) and node:
                k = rng.choice(sorted(node))
                if depth < 4 and rng.random() < 0.6 and isinstance(node[k], (dict, list)):
                    mutate(node[k], depth + 1)
                else:
                    node[k] = rng.choice(junk)
            elif isinstance(node, list) and node:
                i = rng.randrange(len(node))
                if depth < 4 and rng.random() < 0.6 and isinstance(node[i], (dict, list)):
                    mutate(node[i], depth + 1)
                else:
                    node[i] = rng.choice(junk)

        for _ in range(400):
            raw = copy.deepcopy(self.raw)
            for _ in range(rng.randint(1, 4)):
                mutate(raw)
            problems = M.validate_module(raw)
            self.assertIsInstance(problems, list)
        for bad in (None, [], "x", 5):
            self.assertTrue(M.validate_module(bad))


if __name__ == "__main__":
    unittest.main()
