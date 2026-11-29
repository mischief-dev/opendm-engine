"""WP2 interactive objects (#223): doors, levers and containers against the fixture module."""

from __future__ import annotations

import copy
import json
import random
import unittest
from typing import Any

from srd2024.dm import objects as O
from srd2024.dm.module import engine_terrain, load_fixture, validate_module
from srd2024.engine.character import compile_character
from srd2024.engine.dice import DeterministicRNG
from srd2024.engine.store import RulesStore

# Positions next to each fixture object.
NEAR = {
    "vault-door": {"x": 10, "y": 25},
    "lever-01": {"x": 55, "y": 5},
    "chest-01": {"x": 15, "y": 10},
    "door-guard": {"x": 20, "y": 30},
}


def _obj(module: dict[str, Any], oid: str) -> dict[str, Any]:
    return next(o for o in module["objects"] if o["id"] == oid)


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_fixture()
        cls.rules = RulesStore()
        prefabs = {p["id"]: p for p in cls.module["prefabs"]}
        cls.bram = O.actor_from_combatant(compile_character(prefabs["bram"]["spec"], cls.rules), "bram")
        cls.talia = O.actor_from_combatant(compile_character(prefabs["talia"]["spec"], cls.rules), "talia")
        cls.bram_items = prefabs["bram"]["items"]

    def fresh(self) -> dict[str, Any]:
        st = O.initial_object_state(self.module)
        return O.give_starting_items(st, "bram", self.bram_items)

    def act(
        self,
        state: dict[str, Any],
        oid: str,
        action: Any,
        *,
        actor: dict[str, Any] | None = None,
        pos: dict[str, int] | None = None,
        rolls: list[int] | None = None,
        seed: int = 7,
        see: bool = True,
        budget: dict[str, Any] | None = None,
        in_combat: bool = False,
        module: dict[str, Any] | None = None,
        intent: Any = None,
    ):
        actor = actor or self.bram
        if intent is None:
            intent = {"actor_id": actor["id"], "object_id": oid, "action": action}
        return O.resolve_object(
            module or self.module,
            state,
            intent,
            actor=actor,
            actor_pos=pos or NEAR.get(oid, {"x": 10, "y": 30}),
            can_see=lambda p: see,
            budget={"action": 1} if budget is None else budget,
            rng=DeterministicRNG(seed, roll_overrides=rolls),
            event_id=42,
            in_combat=in_combat,
        )

    def ok(self, res: Any) -> dict[str, Any]:
        self.assertFalse(O.is_rejection(res), res)
        return res

    def rej(self, res: Any, reason: str) -> None:
        self.assertTrue(O.is_rejection(res), res)
        self.assertEqual(res["reason"], reason, res)


class TestActorAndState(_Base):
    def test_actor_from_compiled_character(self) -> None:
        self.assertEqual(self.bram["abilities"]["str"], 17)
        self.assertIn("athletics", self.bram["skills"])
        self.assertEqual(self.bram["tool_proficiencies"], [])  # fighter: tools held, not proficient
        self.assertEqual(self.talia["proficiency_bonus"], 2)

    def test_actor_from_combatant_and_rogue_tools(self) -> None:
        comb = {"id": "pc-x", "abilities": {"str": 10, "dex": 16}, "proficiency_bonus": 3, "source_id": "classes:rogue"}
        a = O.actor_from_combatant(comb)
        self.assertEqual(a["id"], "pc-x")
        self.assertEqual(a["tool_proficiencies"], ["thieves-tools"])
        self.assertEqual(a["abilities"]["con"], 10)
        self.assertEqual(a["skills"], [])
        sb = {"skill_proficiencies": ["sleight-of-hand"], "abilities": {}, "class": "classes:fighter"}
        self.assertEqual(O.actor_from_combatant(sb, "y")["skills"], ["sleight_of_hand"])

    def test_initial_state_shape(self) -> None:
        st = self.fresh()
        json.dumps(st)
        self.assertEqual(st["objects"]["vault-door"], {"state": "barred", "hp": 18, "uses": {}})
        self.assertEqual(st["objects"]["chest-01"]["uses"], {"open": 0})
        self.assertEqual(st["items"]["chest-01"], ["toll-ledger"])
        self.assertEqual(st["items"]["bram"], ["thieves-tools"])
        self.assertEqual(st["secrets_revealed"], [])
        again = O.give_starting_items(st, "bram", ["thieves-tools"])
        self.assertEqual(again["items"]["bram"], ["thieves-tools"])

    def test_blocking_states_feed_engine_terrain(self) -> None:
        st = self.fresh()
        bs = O.blocking_states(self.module, st)
        self.assertEqual(bs["vault-door"], "barred")
        self.assertIn([10, 20], engine_terrain(self.module, bs)["walls"])
        st["objects"]["vault-door"]["state"] = "open"
        self.assertNotIn([10, 20], engine_terrain(self.module, O.blocking_states(self.module, st))["walls"])


class TestFixturePaths(_Base):
    def test_mockup_sequence(self) -> None:
        st = self.fresh()
        # Bash while barred.
        res, st2 = self.act(st, "vault-door", "bash")
        self.rej(res, "barred")
        self.assertEqual(st2, st)
        # Pull the lever: fail first (seeded 2 + 5 = 7 < 15), then succeed.
        res, st = self.act(st, "lever-01", "pull", rolls=[2])
        self.ok(res)
        self.assertFalse(res["success"])
        self.assertEqual(res["state_after"], "stuck")
        self.assertEqual(res["linked_effects"], [])
        self.assertEqual(res["rolls"][0]["total"], 7)
        self.assertEqual(st["objects"]["vault-door"]["state"], "barred")
        res, st = self.act(st, "lever-01", "pull", rolls=[12])
        self.ok(res)
        self.assertTrue(res["success"])
        self.assertEqual(res["rolls"][0], {"kind": "check", "skill": "athletics", "dc": 15, "rolls": [12],
                                           "modifier": 5, "total": 17, "success": True})
        self.assertEqual(res["state_after"], "down")
        self.assertEqual(res["linked_effects"], [{"object_id": "vault-door", "state_before": "barred", "state_after": "locked"}])
        self.assertFalse(res["sight_changed"])  # barred -> locked both block
        self.assertEqual(st["objects"]["vault-door"]["state"], "locked")
        # Bash partial: 7 + 3 = 10, HP 18 -> 8.
        res, st = self.act(st, "vault-door", "bash", rolls=[7])
        self.ok(res)
        self.assertEqual((res["damage"], res["object_hp"], res["state_after"]), (10, 8, "locked"))
        self.assertTrue(res["noise"])
        self.assertFalse(res["move_changed"])
        self.assertEqual(res["rolls"][0]["kind"], "damage")
        # Bash to broken: 8 + 3 = 11, HP 8 -> 0.
        res, st = self.act(st, "vault-door", "bash", rolls=[8])
        self.ok(res)
        self.assertEqual((res["object_hp"], res["state_before"], res["state_after"]), (0, "locked", "broken"))
        self.assertTrue(res["sight_changed"])
        self.assertTrue(res["move_changed"])
        self.assertEqual(res["costs"], {"action": 1, "movement_ft": 0})
        self.assertNotIn([10, 20], engine_terrain(self.module, O.blocking_states(self.module, st))["walls"])

    def _locked(self) -> dict[str, Any]:
        st = self.fresh()
        st["objects"]["vault-door"]["state"] = "locked"
        return st

    def test_pick_to_open(self) -> None:
        # Fighter with tools, not proficient: DEX 14 -> +2 only. 13 + 2 = 15 meets DC 15.
        res, st = self.act(self._locked(), "vault-door", "pick", rolls=[13])
        self.ok(res)
        self.assertEqual(res["rolls"][0]["modifier"], 2)
        self.assertTrue(res["success"])
        self.assertEqual(res["state_after"], "open")
        self.assertTrue(res["sight_changed"])
        self.assertFalse(res["noise"])
        res, _ = self.act(self._locked(), "vault-door", "pick", rolls=[12])
        self.assertFalse(self.ok(res)["success"])
        self.assertEqual(res["state_after"], "locked")

    def test_rogue_tool_proficiency_adds_bonus(self) -> None:
        rogue = {"id": "rog", "abilities": {"dex": 14}, "proficiency_bonus": 2, "skills": [], "tool_proficiencies": ["thieves-tools"]}
        st = O.give_starting_items(self._locked(), "rog", ["thieves-tools"])
        res, _ = self.act(st, "vault-door", "pick", actor=rogue, rolls=[11])
        self.assertEqual(self.ok(res)["rolls"][0]["modifier"], 4)
        self.assertTrue(res["success"])

    def test_force(self) -> None:
        res, st = self.act(self._locked(), "vault-door", "force", rolls=[15])  # 15 + 5 = 20
        self.ok(res)
        self.assertTrue(res["success"])
        self.assertEqual(res["state_after"], "open")
        self.assertTrue(res["noise"])
        res, _ = self.act(self._locked(), "vault-door", "force", rolls=[14])
        self.assertFalse(self.ok(res)["success"])
        self.assertFalse(res["noise"])  # no on_failure branch

    def test_lever_push_and_pull_free(self) -> None:
        st = self.fresh()
        _, st = self.act(st, "lever-01", "pull", rolls=[20])
        res, st = self.act(st, "lever-01", "push")
        self.assertEqual(self.ok(res)["state_after"], "up")
        self.assertEqual(res["rolls"], [])
        res, st = self.act(st, "lever-01", "pull_free")
        self.ok(res)
        self.assertEqual(res["state_after"], "down")
        self.assertEqual(res["linked_effects"], [])  # door no longer barred: the link doesn't fire

    def test_guard_door_open_close(self) -> None:
        st = self.fresh()
        res, st = self.act(st, "door-guard", "open", budget={"action": 0})
        self.ok(res)
        self.assertEqual(res["costs"], {"action": 0, "movement_ft": 0})
        self.assertTrue(res["sight_changed"] and res["move_changed"])
        res, st = self.act(st, "door-guard", "close", budget={"action": 0})
        self.assertEqual(self.ok(res)["state_after"], "closed")
        self.rej(self.act(st, "door-guard", "close")[0], "wrong_state")

    def test_chest_once(self) -> None:
        st = self.fresh()
        res, st = self.act(st, "chest-01", "open")
        self.ok(res)
        self.assertEqual(res["secrets_revealed"], ["ledger-debt"])
        self.assertEqual(res["items_transferred"], [{"item_id": "toll-ledger", "from_id": "chest-01", "to_id": "bram"}])
        self.assertEqual(st["items"]["bram"], ["thieves-tools", "toll-ledger"])
        self.assertEqual(st["items"]["chest-01"], [])
        self.assertEqual(st["secrets_revealed"], ["ledger-debt"])
        self.assertEqual(st["objects"]["chest-01"]["uses"], {"open": 1})
        res2, st2 = self.act(st, "chest-01", "open")
        self.assertIn(res2["reason"], ("wrong_state", "no_uses_left"))
        self.assertEqual(st2, st)
        # Even forced back to closed (replay or reconnect), nothing fires twice.
        st["objects"]["chest-01"]["state"] = "closed"
        self.rej(self.act(st, "chest-01", "open")[0], "no_uses_left")
        st["objects"]["chest-01"]["uses"] = {"open": 0}
        res3, st3 = self.act(st, "chest-01", "open")
        self.assertEqual(self.ok(res3)["secrets_revealed"], [])
        self.assertEqual(res3["items_transferred"], [])
        self.assertEqual(st3["secrets_revealed"], ["ledger-debt"])
        self.assertEqual(st3["items"]["bram"], ["thieves-tools", "toll-ledger"])


class TestRejections(_Base):
    def test_every_reason(self) -> None:
        st = self.fresh()
        locked = copy.deepcopy(st)
        locked["objects"]["vault-door"]["state"] = "locked"
        self.rej(self.act(st, "nope", "open")[0], "unknown_object")
        self.rej(self.act(st, "chest-01", "open", see=False)[0], "not_visible")
        self.rej(self.act(st, "chest-01", "open", pos={"x": 10, "y": 30})[0], "out_of_reach")
        self.rej(self.act(st, "chest-01", "kick")[0], "bad_action")
        self.rej(self.act(st, "vault-door", "pick")[0], "barred")
        self.rej(self.act(locked, "door-guard", "close")[0], "wrong_state")
        no_tools = O.initial_object_state(self.module)
        no_tools["objects"]["vault-door"]["state"] = "locked"
        self.rej(self.act(no_tools, "vault-door", "pick")[0], "missing_tool")
        used = copy.deepcopy(st)
        used["objects"]["chest-01"]["uses"]["open"] = 1
        self.rej(self.act(used, "chest-01", "open")[0], "no_uses_left")
        self.rej(self.act(st, "chest-01", "open", budget={"action": 0})[0], "insufficient_actions")
        self.rej(self.act(st, "chest-01", "open", in_combat=True)[0], "in_combat")
        self.rej(self.act(st, "chest-01", "open", intent={"actor_id": "talia", "object_id": "chest-01", "action": "open"})[0],
                 "not_your_turn")

    def test_locked_reason(self) -> None:
        mod = copy.deepcopy(self.module)
        _obj(mod, "vault-door")["actions"].append(
            {"id": "open", "from_states": ["open"], "resolve": "auto", "on_success": {"set_state": "open"}})
        st = self.fresh()
        st["objects"]["vault-door"]["state"] = "locked"
        self.rej(self.act(st, "vault-door", "open", module=mod)[0], "locked")

    def test_order(self) -> None:
        st = self.fresh()
        # Not visible beats out of reach and bad action; reach beats bad action.
        self.rej(self.act(st, "chest-01", "kick", see=False, pos={"x": 60, "y": 40})[0], "not_visible")
        self.rej(self.act(st, "chest-01", "kick", pos={"x": 60, "y": 40})[0], "out_of_reach")
        self.rej(self.act(st, "vault-door", "kick")[0], "bad_action")
        self.rej(self.act(st, "chest-01", "open", budget={"action": 0}, in_combat=True)[0], "insufficient_actions")

    def test_reach_is_chebyshev(self) -> None:
        st = self.fresh()
        for pos in ({"x": 15, "y": 10}, {"x": 20, "y": 5}, {"x": 15, "y": 5}, {"x": 20, "y": 10}):
            self.ok(self.act(st, "chest-01", "open", pos=pos)[0])
        self.rej(self.act(st, "chest-01", "open", pos={"x": 10, "y": 10})[0], "out_of_reach")

    def test_hidden_is_unknown(self) -> None:
        mod = copy.deepcopy(self.module)
        _obj(mod, "chest-01")["hidden"] = True
        st = self.fresh()
        hidden, st2 = self.act(st, "chest-01", "open", module=mod)
        missing, _ = self.act(st, "chest-02", "open", module=mod)
        self.rej(hidden, "unknown_object")
        self.assertEqual(hidden["detail"], missing["detail"])
        self.assertEqual({k: v for k, v in hidden.items() if k != "object_id"},
                         {k: v for k, v in missing.items() if k != "object_id"})
        self.assertEqual(st2, st)
        self.assertEqual(O.object_views_for(mod, st, ["chest-01", "lever-01"])[0]["id"], "lever-01")
        self.assertEqual(len(O.object_views_for(mod, st, ["chest-01"])), 0)

    def test_rejection_does_not_draw(self) -> None:
        rng = DeterministicRNG(3)
        O.resolve_object(self.module, self.fresh(), {"actor_id": "bram", "object_id": "lever-01", "action": "pull"},
                         actor=self.bram, actor_pos=NEAR["lever-01"], can_see=lambda p: True, budget={"action": 0},
                         rng=rng, event_id=1)
        self.assertEqual(rng.draw_index, 0)


class TestPurityDeterminismLeaks(_Base):
    def test_inputs_not_mutated(self) -> None:
        mod = copy.deepcopy(self.module)
        st = self.fresh()
        actor = copy.deepcopy(self.bram)
        budget = {"action": 1}
        pos = dict(NEAR["chest-01"])
        intent = {"actor_id": "bram", "object_id": "chest-01", "action": "open"}
        snap = copy.deepcopy((mod, st, actor, budget, pos, intent))
        res, new = O.resolve_object(mod, st, intent, actor=actor, actor_pos=pos, can_see=lambda p: True,
                                    budget=budget, rng=DeterministicRNG(1), event_id=5)
        self.ok(res)
        self.assertEqual((mod, st, actor, budget, pos, intent), snap)
        self.assertIsNot(new, st)
        new["items"]["bram"].append("x")
        self.assertEqual(st, snap[1])

    def test_determinism(self) -> None:
        for seed in range(1, 30):
            st = self.fresh()
            st["objects"]["vault-door"]["state"] = "locked"
            a = self.act(st, "vault-door", "bash", seed=seed)
            b = self.act(st, "vault-door", "bash", seed=seed)
            self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))
            c = self.act(st, "lever-01", "pull", seed=seed)
            d = self.act(st, "lever-01", "pull", seed=seed)
            self.assertEqual(c, d)

    def test_damage_threshold(self) -> None:
        mod = copy.deepcopy(self.module)
        _obj(mod, "vault-door")["damage_threshold"] = 10
        st = self.fresh()
        st["objects"]["vault-door"]["state"] = "locked"
        res, st2 = self.act(st, "vault-door", "bash", rolls=[5], module=mod)  # 8 < 10
        self.ok(res)
        self.assertEqual((res["damage"], res["object_hp"], res["success"], res["noise"]), (0, 18, False, False))
        res, _ = self.act(st, "vault-door", "bash", rolls=[7], module=mod)  # 10 >= 10
        self.assertEqual((res["damage"], res["object_hp"]), (10, 8))

    def test_damage_minimum_one(self) -> None:
        weak = {"id": "bram", "abilities": {"str": 3}, "proficiency_bonus": 2, "skills": [], "tool_proficiencies": []}
        st = self.fresh()
        st["objects"]["vault-door"]["state"] = "locked"
        res, _ = self.act(st, "vault-door", "bash", actor=weak, rolls=[1])
        self.assertEqual((res["damage"], res["object_hp"]), (1, 17))

    def test_views_are_player_safe(self) -> None:
        mod = copy.deepcopy(self.module)
        _obj(mod, "chest-01")["hidden"] = True
        st = self.fresh()
        views = O.object_views_for(mod, st, [o["id"] for o in mod["objects"]] + ["ghost", 7, None])
        blob = json.dumps(views)
        self.assertNotIn("chest-01", blob)
        self.assertNotIn("toll-ledger", blob)
        for o in mod["objects"]:
            for txt in (o.get("story") or {}).values():
                self.assertNotIn(txt, blob)
        for s in mod["secrets"]:
            self.assertNotIn(s["id"], blob)
            self.assertNotIn(s["text"], blob)
        for banned in ("story", "contents", "links", "dc", "DC", "thieves", "from_states", "hidden", "hp"):
            self.assertNotIn(banned, blob)
        for v in views:
            self.assertEqual(set(v), {"id", "kind", "pos", "state", "name", "actions"})
        door = next(v for v in views if v["id"] == "vault-door")
        self.assertEqual(door["actions"], [])  # nothing is possible while barred
        st["objects"]["vault-door"]["state"] = "locked"
        door = O.object_views_for(mod, st, ["vault-door"])[0]
        self.assertEqual(door["actions"], ["pick", "bash", "force"])

    def test_rejection_details_are_safe(self) -> None:
        mod = copy.deepcopy(self.module)
        _obj(mod, "chest-01")["hidden"] = True
        st = self.fresh()
        texts = [s["text"] for s in mod["secrets"]] + [s["id"] for s in mod["secrets"]]
        for o in mod["objects"]:
            texts += list((o.get("story") or {}).values())
        for oid in ("chest-01", "vault-door", "lever-01", "nope"):
            for action in ("open", "pick", "pull", "zzz"):
                res, _ = self.act(st, oid, action, module=mod)
                if O.is_rejection(res):
                    self.assertNotIn("chest", res["detail"])
                    for t in texts:
                        self.assertNotIn(t, json.dumps(res))


class TestFuzz(_Base):
    def test_malformed_intents_never_raise(self) -> None:
        rnd = random.Random(223)
        junk: list[Any] = [None, 1, -5, 3.5, True, "", "x" * 10000, [], {}, ["chest-01"], {"a": 1}, "chest-01",
                           "vault-door", "open", "bash", "pull", "\u0000", "../../etc", "lever-01"]
        st = self.fresh()
        snap = copy.deepcopy(st)
        for _ in range(600):
            intent: Any
            if rnd.random() < 0.1:
                intent = rnd.choice(junk)
            else:
                intent = {}
                for key in ("actor_id", "object_id", "action", "tool"):
                    if rnd.random() < 0.85:
                        intent[key] = rnd.choice(junk + ["bram"])
            budget = rnd.choice([{"action": 1}, {"action": "1"}, {}, None, {"action": 10**9}, {"action": -1}])
            pos = rnd.choice([NEAR["chest-01"], NEAR["vault-door"], {"x": "a"}, None, [15, 10], {}])
            res, new = O.resolve_object(self.module, st, intent, actor=self.bram, actor_pos=pos,  # type: ignore[arg-type]
                                        can_see=lambda p: True, budget=budget, rng=DeterministicRNG(1),  # type: ignore[arg-type]
                                        event_id=1)
            json.dumps(res)
            json.dumps(new)
            self.assertLessEqual(len(res["object_id"]), O.ID_ECHO_MAX)
            self.assertLessEqual(len(res["action"]), O.ID_ECHO_MAX)
            if not (isinstance(intent, dict) and intent.get("actor_id") in (None, "bram")
                    and isinstance(intent.get("object_id"), str) and intent["object_id"] in NEAR and isinstance(intent.get("action"), str)):
                self.assertTrue(O.is_rejection(res), (intent, res))
        self.assertEqual(st, snap)


class TestModuleValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_fixture()

    def problems(self, mutate) -> list[str]:
        m = copy.deepcopy(self.module)
        mutate(m)
        return validate_module(m)

    def test_fixture_is_valid(self) -> None:
        self.assertEqual(validate_module(self.module), [])

    def test_invalid_modules(self) -> None:
        def link_missing(m):
            _obj(m, "lever-01")["actions"][0]["on_success"]["links"][0]["object_id"] = "nope"

        def secret_missing(m):
            _obj(m, "chest-01")["actions"][0]["on_success"]["reveal_secrets"] = ["nope"]

        def unreachable(m):
            o = _obj(m, "door-guard")
            o["states"].append({"id": "jammed"})
            o["actions"].append({"id": "unjam", "from_states": ["jammed"], "resolve": "auto"})

        def bad_link_state(m):
            _obj(m, "lever-01")["actions"][0]["on_success"]["links"][0]["set_state"] = "melted"

        def give_not_in_contents(m):
            _obj(m, "chest-01")["actions"][0]["on_success"]["give_items"] = ["thieves-tools"]

        def damage_without_hp(m):
            del _obj(m, "vault-door")["hp"]

        def tool_not_item(m):
            _obj(m, "vault-door")["actions"][0]["tool"] = "crowbar"

        def bad_reuse(m):
            _obj(m, "chest-01")["actions"][0]["reuse"] = 0

        def trap_kind(m):
            _obj(m, "chest-01")["kind"] = "trap"

        cases = {
            link_missing: "does not name an object",
            secret_missing: "'nope' does not exist",
            unreachable: "can never run",
            bad_link_state: "is not a state of 'vault-door'",
            give_not_in_contents: "is not in objects.chest-01.contents",
            damage_without_hp: "needs objects.vault-door.hp",
            tool_not_item: "is not an item",
            bad_reuse: "reuse must be",
            trap_kind: "is reserved",
        }
        for mutate, needle in cases.items():
            with self.subTest(mutate.__name__):
                probs = self.problems(mutate)
                self.assertTrue(any(needle in p for p in probs), probs)


if __name__ == "__main__":
    unittest.main()
