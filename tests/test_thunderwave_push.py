"""opendm COS-182: Thunderwave's 10-ft push on a failed Constitution save was never applied.

Mira Vos (alpha.opendm.dev, Collapsed Barrack Hall) at (110, 90) cast Thunderwave; Skeleton 1 at
(120, 75) failed its save and Skeleton 2 at (135, 80) succeeded, and neither moved. SRD 5.2:
on a failed save a creature is pushed 10 feet away from the caster (no Prone). The rules data
already carries it (``buffs: [{"kind": "forced_push_ft", "value": 10, "trigger": "on_fail"}]``);
``cast_spell`` now applies it, after the damage, with the Push mastery's geometry (``push_line``).
Forced movement never provokes Opportunity Attacks.
"""

from __future__ import annotations

import copy
import unittest
from typing import Any
from unittest import mock

from srd2024.arena import load_scenario
from srd2024.engine import combat
from srd2024.engine.combat import distance_ft, step
from srd2024.engine.store import RulesStore

BOUNDS = {"min_x": 0, "min_y": 0, "max_x": 200, "max_y": 200}


class TestThunderwavePush(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()
        scen = load_scenario("wyrmling-lair", cls.rules)
        cls.caster = copy.deepcopy(next(c for c in scen["combatants"] if c["id"] == "pc-lyra"))
        sc = cls.caster["statblock"]["spellcasting"]
        sc["prepared_spells"] = sorted(set(sc.get("prepared_spells") or []) | {"thunderwave"})
        sc["slots"] = {str(lvl): 9 for lvl in range(1, 10)}
        cls.enemy = copy.deepcopy(next(c for c in scen["combatants"] if c["id"] == "hound-1"))

    def _state(self, caster_pos: dict[str, int], foes: dict[str, dict[str, int]], *, hp: int | None = None,
               bounds: dict[str, int] | None = BOUNDS, walls: list[list[int]] | None = None) -> dict[str, Any]:
        caster = {**copy.deepcopy(self.caster), "position": dict(caster_pos)}
        cs = [caster]
        for fid, pos in foes.items():
            e = {**copy.deepcopy(self.enemy), "id": fid, "name": fid, "position": dict(pos)}
            if hp is not None:
                e["hp"] = hp
                e["max_hp"] = max(int(e.get("max_hp", hp)), hp)
            cs.append(e)
        start: dict[str, Any] = {"type": "start_encounter", "seed": 5, "combatants": cs}
        if bounds is not None:
            start["bounds"] = bounds
        if walls is not None:
            start["terrain"] = {"walls": walls}
        st = step(None, start, self.rules)["state"]
        st["active_index"] = st["turn_order"].index("pc-lyra")
        st["combatants"]["pc-lyra"]["turn_resources"].update({"action": True, "bonus_action": True, "reaction": True})
        return st

    def _cast(self, st: dict[str, Any], targets: list[str], *, fail: set[str]) -> dict[str, Any]:
        real = combat._roll_save

        def rigged(s: dict[str, Any], tid: str, *a: Any, **kw: Any) -> dict[str, Any]:
            ev = real(s, tid, *a, **kw)
            return {**ev, "success": tid not in fail}

        intent = {"type": "cast_spell", "actor_id": "pc-lyra", "spell": "thunderwave", "slot_level": 1,
                  "target_ids": targets}
        with mock.patch.object(combat, "_roll_save", rigged):
            out = step(copy.deepcopy(st), intent, self.rules)
        self.assertNotEqual(out.get("status"), "invalid", out.get("errors") or out)
        return out

    @staticmethod
    def _pos(out: dict[str, Any], cid: str) -> dict[str, int]:
        p = out["state"]["combatants"][cid]["position"]
        return {"x": int(p["x"]), "y": int(p["y"])}

    @staticmethod
    def _pushes(out: dict[str, Any]) -> list[dict[str, Any]]:
        return [e for e in out.get("events") or [] if e.get("type") == "forced_movement"]

    def test_mira_replay_failed_save_pushes_skeleton_1_to_130_65(self) -> None:
        st = self._state({"x": 110, "y": 90}, {"skel-1": {"x": 120, "y": 75}, "skel-2": {"x": 135, "y": 80}},
                         hp=200)
        out = self._cast(st, ["skel-1", "skel-2"], fail={"skel-1"})
        self.assertEqual(self._pos(out, "skel-1"), {"x": 130, "y": 65})
        self.assertEqual(distance_ft({"x": 110, "y": 90}, self._pos(out, "skel-1")), 25)
        self.assertEqual(self._pos(out, "skel-2"), {"x": 135, "y": 80}, "it saved: not pushed")
        pushes = self._pushes(out)
        self.assertEqual(len(pushes), 1)
        ev = pushes[0]
        self.assertEqual((ev["actor_id"], ev["target_id"], ev["spell"], ev["distance_ft"]),
                         ("pc-lyra", "skel-1", "thunderwave", 10))
        self.assertEqual(ev["from_pos"], {"x": 120, "y": 75})
        self.assertEqual(ev["to_pos"], {"x": 130, "y": 65})
        self.assertNotIn("stopped_by", ev)
        self.assertIn("skel-1 is pushed 10 ft away.", out["narrative_hooks"])

    def test_failed_save_pushes_10_ft_away(self) -> None:
        st = self._state({"x": 50, "y": 50}, {"h": {"x": 55, "y": 50}}, hp=200)
        out = self._cast(st, ["h"], fail={"h"})
        self.assertEqual(self._pos(out, "h"), {"x": 65, "y": 50})
        self.assertEqual(distance_ft({"x": 50, "y": 50}, self._pos(out, "h")), 15, "5 ft + 10 ft")

    def test_successful_save_is_not_pushed(self) -> None:
        st = self._state({"x": 50, "y": 50}, {"h": {"x": 55, "y": 50}}, hp=200)
        out = self._cast(st, ["h"], fail=set())
        self.assertEqual(self._pos(out, "h"), {"x": 55, "y": 50})
        self.assertEqual(self._pushes(out), [])

    def test_bounds_stop_the_push_early(self) -> None:
        st = self._state({"x": 50, "y": 50}, {"h": {"x": 55, "y": 50}}, hp=200,
                         bounds={"min_x": 0, "min_y": 0, "max_x": 60, "max_y": 100})
        out = self._cast(st, ["h"], fail={"h"})
        self.assertEqual(self._pos(out, "h"), {"x": 60, "y": 50})
        ev = self._pushes(out)[0]
        self.assertEqual((ev["distance_ft"], ev["stopped_by"]), (5, "bounds"))

    def test_a_wall_stops_the_push_early(self) -> None:
        st = self._state({"x": 50, "y": 50}, {"h": {"x": 55, "y": 50}}, hp=200, walls=[[65, 50]])
        out = self._cast(st, ["h"], fail={"h"})
        self.assertEqual(self._pos(out, "h"), {"x": 60, "y": 50})
        ev = self._pushes(out)[0]
        self.assertEqual((ev["distance_ft"], ev["stopped_by"]), (5, "wall"))

    def test_an_occupied_square_makes_a_partial_push(self) -> None:
        st = self._state({"x": 50, "y": 50}, {"h": {"x": 55, "y": 50}, "b": {"x": 65, "y": 50}}, hp=200)
        out = self._cast(st, ["h"], fail={"h"})
        self.assertEqual(self._pos(out, "h"), {"x": 60, "y": 50})
        ev = self._pushes(out)[0]
        self.assertEqual((ev["distance_ft"], ev.get("blocked_by"), ev.get("stopped_by")), (5, "b", "occupied"))

    def test_the_next_square_occupied_means_no_push(self) -> None:
        st = self._state({"x": 50, "y": 50}, {"h": {"x": 55, "y": 50}, "b": {"x": 60, "y": 50},
                                              "c": {"x": 65, "y": 50}}, hp=200)
        out = self._cast(st, ["h"], fail={"h"})
        self.assertEqual(self._pos(out, "h"), {"x": 55, "y": 50})
        self.assertEqual(self._pushes(out)[0]["distance_ft"], 0)

    def test_a_target_the_spell_drops_is_not_pushed(self) -> None:
        st = self._state({"x": 50, "y": 50}, {"h": {"x": 55, "y": 50}}, hp=1)
        out = self._cast(st, ["h"], fail={"h"})
        self.assertLessEqual(int(out["state"]["combatants"]["h"]["hp"]), 0)
        self.assertEqual(self._pos(out, "h"), {"x": 55, "y": 50})
        self.assertEqual(self._pushes(out), [])

    def test_the_push_provokes_no_opportunity_attack(self) -> None:
        # h starts in the caster's reach and is pushed out of it: forced movement, so the caster
        # (her Reaction unspent) gets no Opportunity Attack.
        st = self._state({"x": 50, "y": 50}, {"h": {"x": 55, "y": 50}}, hp=200)
        out = self._cast(st, ["h"], fail={"h"})
        self.assertEqual(self._pos(out, "h"), {"x": 65, "y": 50})
        self.assertEqual([e for e in out.get("events") or [] if e.get("type") == "opportunity_attack"], [])
        self.assertTrue(out["state"]["combatants"]["pc-lyra"]["turn_resources"].get("reaction"))


if __name__ == "__main__":
    unittest.main()
