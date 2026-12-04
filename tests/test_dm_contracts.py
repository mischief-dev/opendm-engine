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
        self.assertEqual(set(typing.get_args(C.NarratorMode)), {"off", "offline", "broker", "llm"})
        self.assertEqual(set(typing.get_args(C.TileVisibility)), {"hidden", "remembered", "visible"})


class PlayerSafeShapesTests(unittest.TestCase):
    """MF1: party-scope payloads can't carry DCs, object HP, linked effects or enemy HP numbers."""

    RESULT = {
        "event_id": 9, "actor_id": "bram", "object_id": "lever-01", "action": "pull", "success": True,
        "state_before": "stuck", "state_after": "down",
        "rolls": [{"kind": "check", "skill": "athletics", "dc": 15, "rolls": [14], "modifier": 2, "total": 16, "success": True}],
        "costs": {"action": 1}, "damage": 0, "object_hp": None,
        "linked_effects": [{"object_id": "vault-door", "state_before": "barred", "state_after": "locked"}],
        "secrets_revealed": [], "items_transferred": [], "noise": False, "sight_changed": False, "move_changed": False,
    }

    def test_player_object_result_drops_dm_fields(self) -> None:
        out = C.player_object_result(self.RESULT)
        blob = json.dumps(out)
        for banned in ("dc", "linked_effects", "vault-door", "barred", "object_hp", "costs", "sight_changed"):
            self.assertNotIn(banned, blob)
        self.assertEqual(out["rolls"][0]["total"], 16)
        self.assertEqual(set(out), set(C.PlayerObjectResult.__required_keys__))

    def test_broke_flag(self) -> None:
        r = dict(self.RESULT, object_hp=0, state_before="locked", state_after="broken", damage=8, rolls=[])
        self.assertTrue(C.player_object_result(r)["broke"])
        self.assertFalse(C.player_object_result(dict(r, object_hp=8, state_after="locked"))["broke"])

    def test_enemy_tokens_have_no_numeric_hp(self) -> None:
        self.assertNotIn("hp", C.TokenView.__annotations__)
        self.assertIn("hp_band", C.TokenView.__required_keys__)
        self.assertTrue({"hp", "hp_max"} <= C.PartyTokenView.__required_keys__)
        self.assertEqual([C.hp_band(h, 10) for h in (10, 9, 5, 0)], ["unhurt", "hurt", "bloodied", "down"])

    def test_every_hook_has_a_stable_fact_key_set(self) -> None:
        self.assertEqual(set(C.HOOK_PAYLOADS), set(C.HOOK_TYPES))
        for hook in C.HOOK_TYPES:
            self.assertTrue(C.hook_fact_keys(hook))
        self.assertEqual(C.hook_fact_keys("object_used"), {"result", "result_dm"})

    def test_choice_prompt_is_a_dm_emit(self) -> None:
        hook_t = typing.get_type_hints(C.DMHookEmit)["hook"]
        self.assertEqual(set(typing.get_args(hook_t)), {"arc_stage_changed", "choice_prompt"})
        self.assertIn("The engine never emits `choice_prompt` itself.", open(C.__file__, encoding="utf-8").read())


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

    def test_link_chains_reach_a_fixed_point(self) -> None:
        # MF2: chain lever -> gate -> portcullis; portcullis' action is reachable only via two hops.
        def obj(oid, x, states, start, actions):
            return {"id": oid, "name": oid, "kind": "lever", "room": "alcove", "pos": {"x": x, "y": 10},
                    "states": [{"id": s} for s in states], "start_state": start, "actions": actions}
        self.raw["objects"] += [
            obj("pc-a", 35, ["up", "down"], "up", [{"id": "pull", "from_states": ["up"], "on_success": {"set_state": "down",
                "links": [{"object_id": "pc-b", "from_states": ["off"], "set_state": "on"}]}}]),
            obj("pc-b", 40, ["off", "on"], "off", [{"id": "spin", "from_states": ["on"], "on_success": {
                "links": [{"object_id": "pc-c", "from_states": ["shut"], "set_state": "ajar"}]}}]),
            obj("pc-c", 45, ["shut", "ajar"], "shut", [{"id": "lift", "from_states": ["ajar"]}]),
        ]
        self.assertEqual(M.validate_module(self.raw), [])
        # Break the first hop: pc-a's pull can never run, so neither can the rest.
        self.raw["objects"][-3]["actions"][0]["from_states"] = ["down"]
        problems = M.validate_module(self.raw)
        for name in ("pc-a.actions.pull", "pc-b.actions.spin", "pc-c.actions.lift"):
            self.assertTrue(any(name in p for p in problems), problems)

    def test_link_from_an_action_that_cannot_run_does_not_count(self) -> None:
        lever = self._obj("lever-01")
        lever["start_state"] = "up"  # pull (from stuck) can no longer run; pull_free still links
        self.assertEqual([p for p in M.validate_module(self.raw) if "vault-door" in p], [])
        lever["actions"] = [a for a in lever["actions"] if a["id"] != "pull_free"]
        problems = M.validate_module(self.raw)
        self.assertTrue(any("vault-door.actions.pick can never run" in p for p in problems), problems)

    def test_critical_secrets_need_two_paths_and_a_fallback(self) -> None:
        # MF3
        sec = next(s for s in self.raw["secrets"] if s["id"] == "ledger-debt")
        self.assertTrue(sec["critical"])
        del sec["fallback"]
        self.assertProblem("has no fallback")
        sec["fallback"] = {"trigger": "choice", "choice": "wren-fate"}
        next(c for c in self.raw["cast"] if c["id"] == "wren")["talk_reveals"] = ["wren-confession"]
        self.assertProblem("ledger-debt is critical but has 1 reveal path")
        sec["fallback"] = {"trigger": "enter_room", "room": "nowhere"}
        self.assertProblem("fallback.room is not a room")

    def test_reading_an_item_counts_as_a_reveal_path(self) -> None:
        # MF3: an item's read_reveals is a path, like an action's reveal_secrets or talk_reveals
        sec = next(s for s in self.raw["secrets"] if s["id"] == "ledger-debt")
        sec["fallback"] = {"trigger": "choice", "choice": "wren-fate"}
        next(c for c in self.raw["cast"] if c["id"] == "wren")["talk_reveals"] = ["wren-confession"]
        self.assertProblem("ledger-debt is critical but has 1 reveal path")
        ledger = next(i for i in self.raw["items"] if i["id"] == "toll-ledger")
        ledger["read_reveals"] = ["ledger-debt"]
        self.assertEqual([p for p in M.validate_module(self.raw) if "ledger-debt" in p], [])
        ledger["read_reveals"] = ["no-such-secret"]
        self.assertProblem("items.toll-ledger.read_reveals: 'no-such-secret' does not exist")
        ledger["read_reveals"] = "ledger-debt"
        self.assertProblem("items.toll-ledger.read_reveals must be a list")

    def test_every_resolution_is_wired(self) -> None:
        # MF4
        self.raw["endings"].pop("on_retreat")
        problems = M.validate_module(self.raw)
        self.assertTrue(any("endings.on_retreat must name a resolution" in p for p in problems), problems)
        self.assertTrue(any("resolutions.retreated is never used" in p for p in problems), problems)
        self.raw["endings"]["on_retreat"] = "party-fell"
        self.assertProblem("outcome 'retreat'")

    def test_huge_room_rect_is_refused_before_rasterizing(self) -> None:
        # MF5: a 10^7-ft rectangle must be rejected without enumerating its cells.
        import time

        self.raw["rooms"][0]["area"] = [[0, 0, 50_000_000, 50_000_000]]
        t0 = time.perf_counter()
        problems = M.validate_module(self.raw)
        self.assertLess(time.perf_counter() - t0, 1.0)
        self.assertTrue(any("area[0] is outside map.bounds" in p for p in problems), problems)
        self.raw["map"]["bounds"] = {"min_x": 0, "min_y": 0, "max_x": 50_000_000, "max_y": 5}
        t0 = time.perf_counter()
        self.assertTrue(M.validate_module(self.raw))
        self.assertLess(time.perf_counter() - t0, 1.0)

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


class IntentGateTests(unittest.TestCase):
    """F1 and F2: the pre-resolution gate rejects before any RNG draw, and leaves state alone."""

    def setUp(self) -> None:
        self.module = M.load_fixture()

    def _state(self) -> dict:
        return {
            "event_id": 4,
            "turn": 2,
            "rng": {"seed": 9, "draw_index": 3},
            "positions": {"bram": {"x": 10, "y": 30}},
        }

    def test_interact_actor_mismatch_is_bad_action_before_rng(self) -> None:
        from srd2024.engine.dice import DeterministicRNG

        state = self._state()
        before = copy.deepcopy(state)
        rng = DeterministicRNG(seed=9, draw_index=3)

        def boom(*_a: object, **_k: object) -> None:
            raise AssertionError("rng drawn")

        rng.roll_die = boom  # type: ignore[method-assign]
        rng.roll_d20 = boom  # type: ignore[method-assign]
        intent = {
            "type": "interact",
            "actor_id": "bram",
            "object": {"actor_id": "wren", "object_id": "door-guard", "action": "open"},
        }
        out = C.screen_exploration_intent(state, intent, rng, module=self.module, event_id=4)
        self.assertIsNotNone(out)
        assert out is not None
        self.assertEqual(out["reason"], "bad_action")
        self.assertEqual(out["detail"], C.BAD_ACTION_DETAIL)
        self.assertEqual(out["actor_id"], "bram")
        self.assertEqual(out["object_id"], "door-guard")
        self.assertEqual(out["action"], "open")
        self.assertEqual(out["event_id"], 4)
        self.assertEqual(set(out), set(C.ObjectRejection.__required_keys__))
        self.assertEqual(state, before)
        self.assertEqual(rng.to_dict(), {"seed": 9, "draw_index": 3})

    def test_matching_or_omitted_inner_actor_is_not_rejected(self) -> None:
        state = self._state()
        match = {
            "type": "interact",
            "actor_id": "bram",
            "object": {"actor_id": "bram", "object_id": "door-guard", "action": "open"},
        }
        omitted = {"type": "interact", "actor_id": "bram", "object": {"object_id": "door-guard", "action": "open"}}
        self.assertIsNone(C.screen_exploration_intent(state, match, module=self.module))
        self.assertIsNone(C.screen_exploration_intent(state, omitted, module=self.module))
        self.assertEqual(state["rng"]["draw_index"], 3)

    def _scout(self, toward: str, kind: str | None = None, *, module: dict | None = None) -> dict | None:
        intent: dict = {"type": "scout", "actor_id": "bram", "toward": toward}
        if kind is not None:
            intent["toward_kind"] = kind
        return C.screen_exploration_intent(self._state(), intent, module=self.module if module is None else module, event_id=1)

    def _assert_scout_bad(self, out: dict | None) -> None:
        self.assertIsNotNone(out)
        assert out is not None
        self.assertEqual(out["reason"], "bad_action")
        self.assertEqual(out["detail"], C.SCOUT_BAD_ACTION_DETAIL)
        for word in ("room", "exit", "vault", "stair-up", "hall", "no-such"):
            self.assertNotIn(word, out["detail"].lower())

    def test_explicit_toward_kind_match(self) -> None:
        self.assertIsNone(self._scout("stair-up", "exit"))
        self.assertIsNone(self._scout("vault", "room"))
        both = {"rooms": [{"id": "hall", "exits": [{"id": "hall"}]}]}
        self.assertIsNone(self._scout("hall", "exit", module=both))
        self.assertIsNone(self._scout("hall", "room", module=both))

    def test_explicit_toward_kind_mismatch(self) -> None:
        state = self._state()
        before = copy.deepcopy(state)
        self._assert_scout_bad(C.screen_exploration_intent(
            state, {"type": "scout", "actor_id": "bram", "toward": "vault", "toward_kind": "exit"}, module=self.module, event_id=1
        ))
        self._assert_scout_bad(self._scout("stair-up", "room"))
        self.assertEqual(state, before)

    def test_absent_toward_kind_unambiguous_id(self) -> None:
        self.assertIsNone(self._scout("stair-up"))
        self.assertIsNone(self._scout("vault"))

    def test_absent_toward_kind_ambiguous_id(self) -> None:
        both = {"rooms": [{"id": "hall", "exits": [{"id": "hall"}]}]}
        self._assert_scout_bad(self._scout("hall", module=both))

    def test_unknown_scout_id(self) -> None:
        # No kind and neither namespace: not the ambiguity rejection. A stated kind that the id is not is bad_action.
        self.assertIsNone(self._scout("no-such"))
        self._assert_scout_bad(self._scout("no-such", "room"))
        self._assert_scout_bad(self._scout("no-such", "exit"))

    def test_fuzzed_intents_never_crash_or_change_state(self) -> None:
        from srd2024.engine.dice import DeterministicRNG

        py = random.Random(229)
        junk = [None, 0, -1, True, 1.5, "", "x" * 80, "bram", "wren", "vault", "stair-up", "exit", "room", [], {}, ["a"]]
        bases = [
            {"type": "move", "actor_id": "bram", "to": {"x": 15, "y": 30}},
            {"type": "talk", "actor_id": "bram", "target_id": "wren", "text": "hello"},
            {"type": "interact", "actor_id": "bram", "object": {"actor_id": "bram", "object_id": "door-guard", "action": "open"}},
            {"type": "scout", "actor_id": "bram", "toward": "stair-up", "toward_kind": "exit"},
            {"type": "scout", "actor_id": "bram", "toward": "vault", "toward_kind": "room"},
            {"type": "choose", "actor_id": "bram", "choice_id": "wren-fate", "option_id": "free"},
            {"type": "retreat", "actor_id": "bram", "exit_id": "stair-up"},
            {"type": "wait", "actor_id": "bram"},
        ]

        def mutate(node: object, depth: int = 0) -> None:
            if isinstance(node, dict) and node:
                k = py.choice(sorted(node))
                if depth < 3 and py.random() < 0.55 and isinstance(node[k], (dict, list)):
                    mutate(node[k], depth + 1)
                else:
                    node[k] = py.choice(junk)
            elif isinstance(node, list) and node:
                i = py.randrange(len(node))
                node[i] = py.choice(junk)

        rejected = 0
        for _ in range(300):
            state = {"event_id": 4, "rng": {"seed": 1, "draw_index": 2}, "note": ["keep"]}
            before = copy.deepcopy(state)
            drng = DeterministicRNG(seed=1, draw_index=2)
            if py.random() < 0.8:
                intent: object = copy.deepcopy(py.choice(bases))
                mutate(intent)
            else:
                intent = py.choice(junk)
            snap = drng.to_dict()
            out = C.screen_exploration_intent(state, intent, drng, module=self.module, event_id=py.choice([0, 4, "no", None]))
            self.assertEqual(state, before)
            self.assertEqual(drng.to_dict(), snap)
            if out is not None:
                rejected += 1
                self.assertEqual(out["reason"], "bad_action")
                self.assertEqual(set(out), set(C.ObjectRejection.__required_keys__))
        self.assertGreater(rejected, 0)


def _emitted_combat_event_types() -> set[str]:
    """Every event type string engine/combat.py actually emits."""
    import ast
    from pathlib import Path

    import srd2024.engine.combat as combat

    tree = ast.parse(Path(combat.__file__).read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "emit" and node.args:
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                found.add(arg.value)
            elif isinstance(arg, ast.IfExp):
                for side in (arg.body, arg.orelse):
                    if isinstance(side, ast.Constant) and isinstance(side.value, str):
                        found.add(side.value)
        if isinstance(node, ast.Dict):
            for key, val in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "type"
                    and isinstance(val, ast.Constant)
                    and isinstance(val.value, str)
                ):
                    found.add(val.value)
    return found


class EngineEventTypeTests(unittest.TestCase):
    def test_closed_set_covers_every_emitter_and_rejects_the_rest(self) -> None:
        import json

        self.assertEqual(set(C.COMBAT_EVENT_TYPES), _emitted_combat_event_types())
        self.assertIn("moved", C.EXPLORATION_EVENT_TYPES)
        self.assertEqual(set(C.ENGINE_EVENT_TYPES), set(C.EXPLORATION_EVENT_TYPES) | set(C.COMBAT_EVENT_TYPES))
        self.assertEqual({m.value for m in C.EngineEventType}, set(C.ENGINE_EVENT_TYPES))
        self.assertTrue(issubclass(C.EngineEventType, str))
        self.assertNotIn("object_rejected", C.ENGINE_EVENT_TYPES)

        for name in C.ENGINE_EVENT_TYPES:
            ev = {"event_id": 1, "turn": 1, "mode": "exploration", "type": name, "actor_id": None, "data": {}}
            raw = json.dumps(ev, sort_keys=True)
            self.assertIs(C.validate_engine_event(ev), ev)
            self.assertEqual(ev["type"], name)
            self.assertNotIsInstance(ev["type"], C.EngineEventType)
            self.assertEqual(json.dumps(ev, sort_keys=True), raw)
            self.assertEqual(json.dumps({"type": C.EngineEventType(name)}), json.dumps({"type": name}))

        for bad in ("object_rejected", "nope", "", None, 1, True, "moved "):
            with self.subTest(bad=bad), self.assertRaises(C.ContractError):
                C.validate_engine_event({"event_id": 1, "turn": 0, "mode": "combat", "type": bad, "actor_id": None, "data": {}})
        with self.assertRaises(C.ContractError):
            C.validate_engine_event(["moved"])

    def test_exploration_emitters_are_in_the_closed_set(self) -> None:
        """Every literal exploration event(), including emit_dm_hook's dm_hook, is a known type."""
        import ast
        from pathlib import Path

        path = Path(C.__file__).resolve().parent / "exploration.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found: set[str] = set()
        dynamic = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "event" and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    found.add(arg.value)
                else:
                    dynamic += 1
        self.assertIn("dm_hook", found)
        self.assertLessEqual(found, set(C.ENGINE_EVENT_TYPES))
        # The one non-literal call wraps a combat event type, which the combat audit already closes.
        self.assertEqual(dynamic, 1)
        ev = {"event_id": 1, "turn": 1, "mode": "exploration", "type": "dm_hook", "actor_id": None, "data": {"hook": "arc_stage_changed", "scope": "party"}}
        self.assertIs(C.validate_engine_event(ev), ev)
        self.assertEqual(ev["type"], "dm_hook")


if __name__ == "__main__":
    unittest.main()
