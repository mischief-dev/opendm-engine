"""#164: per-room `max_rounds` in dungeon definitions, with a dungeon-level default.

From Patrick's Deadly Undead playtest: room 1 (12 enemies) hit the 12-round cap with one Hobgoblin Captain left, so
the whole dungeon recorded a draw. Rooms could already set `max_rounds`. This adds a dungeon-level default.

Precedence: room `max_rounds` > dungeon `max_rounds` > the default (10 in dungeon JSON, 12 in the builder). An
explicit run-level `--max-rounds` still overrides every room, unchanged. Each room's trace records the effective cap
at `rooms[i].config.max_rounds`.
"""

from __future__ import annotations

import copy
import unittest
from typing import Any

from srd2024.arena import HeuristicTacticalDriver
from srd2024.arena import dungeon as dungeon_mod
from srd2024.arena.builder import build_pc_preset, compile_launch_payload, import_builder_json
from srd2024.engine.store import RulesStore


def _ashfall() -> dict[str, Any]:
    raw = copy.deepcopy(dungeon_mod._BUILTIN_DUNGEONS["ashfall-keep"])
    for room in raw["rooms"]:
        room.pop("max_rounds", None)
    return raw


class TestDungeonMaxRounds(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def _caps(self, raw: dict[str, Any]) -> list[int]:
        return [r["max_rounds"] for r in dungeon_mod.load_dungeon(raw, self.rules)["rooms"]]

    def test_precedence_room_then_dungeon_then_default(self) -> None:
        raw = _ashfall()
        self.assertEqual(self._caps(raw), [10, 10, 10], "neither set: the default")
        raw["max_rounds"] = 7
        self.assertEqual(self._caps(raw), [7, 7, 7], "dungeon-level default fills every room")
        raw["rooms"][1]["max_rounds"] = 20
        self.assertEqual(self._caps(raw), [7, 20, 7], "a room's own value wins")
        self.assertEqual(dungeon_mod.load_dungeon(raw, self.rules)["max_rounds"], 7)
        self.assertNotIn("max_rounds", dungeon_mod.load_dungeon(_ashfall(), self.rules))

    def test_built_in_dungeon_unchanged(self) -> None:
        self.assertEqual([r["max_rounds"] for r in dungeon_mod.load_dungeon("ashfall-keep", self.rules)["rooms"]],
                         [r["max_rounds"] for r in dungeon_mod._BUILTIN_DUNGEONS["ashfall-keep"]["rooms"]])

    def test_trace_records_each_rooms_effective_cap(self) -> None:
        raw = _ashfall()
        raw["max_rounds"] = 1
        raw["rooms"][1]["max_rounds"] = 2
        r = self.rules
        t = dungeon_mod.run_dungeon(raw, rules=r, seed=3, party_driver=HeuristicTacticalDriver(r),
                                    enemy_driver=HeuristicTacticalDriver(r))
        for room in t["rooms"]:
            want = 2 if room["scenario"]["id"].endswith(raw["rooms"][1]["id"]) else 1
            self.assertEqual(room["config"]["max_rounds"], want, room["scenario"]["id"])
            self.assertLessEqual(room["rounds"], want)

    def test_invalid_values_are_refused(self) -> None:
        for where, bad in (("room", 0), ("room", "12"), ("room", True), ("dungeon", 0), ("dungeon", 2.5)):
            raw = _ashfall()
            target = raw["rooms"][0] if where == "room" else raw
            target["max_rounds"] = bad
            with self.subTest(where=where, value=bad), self.assertRaises(ValueError):
                dungeon_mod.load_dungeon(raw, self.rules)


class TestBuilderMaxRounds(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def _payload(self, **top: Any) -> dict[str, Any]:
        rooms = [{"id": f"room-{i}", "name": f"Room {i}", "map_preset": "open-hall", "width_ft": 35,
                  "height_ft": 25, "enemies": [{"monster": "goblin-warrior", "count": 1}]} for i in (1, 2, 3)]
        return {"mode": "dungeon", "name": "Caps", "rooms": rooms, "play_as": "pc-aldric", "seed": 5,
                "party": [{"id": "pc-aldric", "spec": build_pc_preset("fighter", 3, self.rules)}], **top}

    def test_launch_payload_default_and_room_override(self) -> None:
        base = compile_launch_payload(self._payload(), self.rules)["dungeon"]
        self.assertEqual([r["max_rounds"] for r in base["rooms"]], [12, 12, 12])
        self.assertNotIn("max_rounds", base)
        body = self._payload(max_rounds=20)
        body["rooms"][2]["max_rounds"] = 5
        out = compile_launch_payload(body, self.rules)["dungeon"]
        self.assertEqual([r["max_rounds"] for r in out["rooms"]], [20, 20, 5])
        self.assertEqual(out["max_rounds"], 20)
        self.assertEqual([r["max_rounds"] for r in dungeon_mod.load_dungeon(out, self.rules)["rooms"]], [20, 20, 5])
        for bad in (0, 51, "20", True):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                compile_launch_payload(self._payload(max_rounds=bad), self.rules)

    def test_import_of_a_dungeon_with_a_default(self) -> None:
        spec = compile_launch_payload(self._payload(max_rounds=18), self.rules)["dungeon"]
        for room in spec["rooms"][:2]:
            room.pop("max_rounds")
        state = import_builder_json(spec, self.rules)["builder_state"]
        self.assertEqual([r["max_rounds"] for r in state["rooms"]], [18, 18, 18])
        self.assertEqual(state["max_rounds"], 18)


if __name__ == "__main__":
    unittest.main()
