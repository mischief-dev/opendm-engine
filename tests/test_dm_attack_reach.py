"""Attack targets and player-safe refusal reasons at the AI DM table (#232), on the real engine."""

from __future__ import annotations

import copy
import json
import unittest
from typing import Any
from unittest import mock

from srd2024.dm import exploration as x
from srd2024.engine import combat
from tests import test_dm_director as td
from tests import test_dm_web as tw

GENERIC = "The engine refused that combat action."


def fight(bram: tuple[int, int], **goblins: tuple[int, int]) -> dict[str, Any]:
    """The guardroom fight on Bram's turn, with Bram (and any goblins named) moved."""
    st = td.in_combat("human", "ai", "ai")
    cs = st["combat"]["state"]
    cs["active_index"] = cs["turn_order"].index("bram")
    spots = {"bram": bram, **{k.replace("_", "-"): v for k, v in goblins.items()}}
    for cid, (px, py) in spots.items():
        cs["combatants"][cid]["position"] = {"x": px, "y": py}
        if cid == "bram":
            st["positions"][cid] = {"x": px, "y": py}
        else:
            st["cast"][cid]["pos"] = {"x": px, "y": py}
    ctx = x._Ctx(st, tw.rules())
    ctx.update_vis()
    return ctx.finish()


def attack(target: str, weapon: Any = "longsword") -> dict[str, Any]:
    return {"type": "attack", "actor_id": "bram", "target_id": target, "weapon": weapon}


def seen(st: dict[str, Any]) -> list[str]:
    return sorted(t["id"] for t in x.player_view(st, "bram")["map"]["tokens"] if t["side"] == "enemy")


class AttackRefusalTests(unittest.TestCase):
    def refused(self, st: dict[str, Any], intent: dict[str, Any]) -> str:
        before = json.dumps(st, sort_keys=True)
        res = x.step_exploration(st, intent, tw.rules())
        self.assertEqual(res["status"], "invalid_intent")
        self.assertEqual(json.dumps(res["state"], sort_keys=True), before)
        for name in ("goblin", "Goblin", " ft"):
            self.assertNotIn(name, res["error"])
        return res["error"]

    def test_the_issue_case_says_out_of_reach(self) -> None:
        st = fight((30, 30))
        self.assertIn("goblin-a", seen(st))
        self.assertEqual(self.refused(st, attack("goblin-a")), "Out of reach: move closer first.")

    def test_range_and_line_of_sight_have_their_own_reasons(self) -> None:
        st = fight((30, 30))
        bow = {"slug": "test-bow", "name": "Bow", "weapon_range": "ranged", "range_normal_ft": 5, "range_long_ft": 10}
        st["combat"]["state"]["combatants"]["bram"]["weapons"].append(bow)
        self.assertEqual(self.refused(st, attack("goblin-a", "test-bow")), "Out of range: move closer first.")
        with mock.patch.object(combat, "has_line_of_sight", return_value=False):
            self.assertEqual(self.refused(fight((45, 30)), attack("goblin-a")), "You don't have a clear line to that target.")

    def test_an_unseen_target_reads_exactly_like_a_made_up_one(self) -> None:
        st = fight((10, 30))  # in the gatehouse, behind the closed door
        self.assertEqual(seen(st), [])
        for weapon in ("longsword", "javelin", "nope", None, 5):
            errors = {self.refused(st, attack(t, weapon)) for t in ("goblin-a", "goblin-b", "wren", "no-such-thing")}
            self.assertEqual(errors, {GENERIC}, weapon)

    def test_only_the_engines_actual_reason_is_given(self) -> None:
        st = fight((30, 30))
        me = st["combat"]["state"]["combatants"]["bram"]
        me["shield_donned"] = True
        me["weapons"][0]["properties"] = ["two-handed"]
        res = x.step_exploration(st, attack("goblin-a"), tw.rules())
        self.assertNotIn("out of reach", res["dm_error"], "refused for its hands before its reach is checked")
        self.assertEqual(self.refused(st, attack("goblin-a")), GENERIC)
        self.assertEqual(self.refused(fight((30, 30)), attack("goblin-a", "nope")), GENERIC)
        self.assertEqual(self.refused(fight((30, 30)), {**attack("goblin-a"), "actor_id": "talia"}), x.NOT_YOUR_TURN)

    def test_the_shared_rule_matches_the_engine_everywhere(self) -> None:
        codes = set()
        for spot in ((30, 30), (35, 35), (45, 30), (45, 35), (50, 35), (60, 25), (10, 30), (20, 40)):
            st = fight(spot)
            cs = st["combat"]["state"]
            for weapon in [w["slug"] for w in cs["combatants"]["bram"]["weapons"]]:
                for foe in ("goblin-a", "goblin-b"):
                    with self.subTest(spot=spot, weapon=weapon, foe=foe):
                        rule = x.weapon_refusal(cs, "bram", foe, weapon)
                        assert rule is not None
                        res = combat.step(copy.deepcopy(cs), attack(foe, weapon), tw.rules())
                        codes.add(rule[0])
                        if rule == ("", ""):
                            self.assertEqual(res["status"], "ok", res["error"])
                        else:
                            self.assertEqual(res["error"], rule[1])
        self.assertLessEqual({"", "out_of_reach", "no_line_of_sight"}, codes)


class AttackTargetTests(unittest.TestCase):
    def targets(self, st: dict[str, Any]) -> dict[str, list[str]]:
        game = td.DMGame(td.MOD, engine_factory=td.engine)
        game.state = st
        return {w["slug"]: w["targets"] for w in game._controls("bram", x.player_view(st, "bram"))["weapons"]}

    def test_each_weapon_lists_only_what_it_can_be_used_on(self) -> None:
        self.assertEqual(self.targets(fight((45, 30)))["longsword"], ["goblin-a"])
        far = self.targets(fight((30, 30)))
        self.assertEqual(far["longsword"], [])
        self.assertEqual(sorted(far["javelin"]), seen(fight((30, 30))))

    def test_unseen_and_dead_enemies_are_never_listed(self) -> None:
        for spot, goblins in (((20, 40), {}), ((10, 30), {"goblin_a": (15, 10)})):  # the second is in javelin range
            st = fight(spot, **goblins)
            self.assertEqual(seen(st), [])
            self.assertEqual(set(map(tuple, self.targets(st).values())), {()})
        # Not just hidden by a wall: an unseen enemy with a clear shot isn't listed either.
        st = fight((45, 30))
        pv = x.player_view(st, "bram")
        pv["map"]["tokens"] = [t for t in pv["map"]["tokens"] if t["id"] != "goblin-a"]
        game = td.DMGame(td.MOD, engine_factory=td.engine)
        game.state = st
        for w in game._controls("bram", pv)["weapons"]:
            self.assertNotIn("goblin-a", w["targets"])
        st = fight((45, 30))
        st["combat"]["state"]["combatants"]["goblin-a"].update(hp=0, alive=False)
        self.assertEqual(self.targets(st)["longsword"], [])

    def test_over_http(self) -> None:
        live = tw._Live()
        self.addCleanup(live.close)
        self.assertEqual(live.api("POST", "/api/dm/start", {"seats": tw.SEATS})[0], 200)
        leaks = tw.LeakChecker(self, live)
        live.game.state = fight((30, 30))
        _, view = live.api("GET", "/api/dm/view?viewer=bram", viewer="bram")
        weapons = {w["slug"]: w for w in view["controls"]["weapons"]}
        self.assertEqual(set(weapons["longsword"]), {"slug", "name", "targets"})
        self.assertEqual(weapons["longsword"]["targets"], [])
        status, body = live.intent(attack("goblin-a"))
        self.assertEqual((status, body["error"]), (422, "Out of reach: move closer first."))
        target = weapons["javelin"]["targets"][0]
        self.assertEqual(live.intent(attack(target, "javelin"))[0], 200, "an offered target is accepted")
        leaks.check_new()
        live.game.state = fight((10, 30))
        replies = [live.intent(attack(t)) for t in ("goblin-a", "no-such-thing")]
        self.assertEqual(json.dumps(replies[0]), json.dumps(replies[1]))
        self.assertEqual(replies[0][0], 422)
        leaks.check_new()


if __name__ == "__main__":
    unittest.main()
