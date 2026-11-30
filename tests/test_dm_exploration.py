"""Exploration turn loop, combat hand-off, views, trace and replay (#220, WP3)."""

from __future__ import annotations

import copy
import json
import os
import random
import unittest
from pathlib import Path

from srd2024.dm import ai_players, exploration as ex
from srd2024.dm.contracts import HOOK_TYPES, TALK_TEXT_MAX
from srd2024.dm.module import load_fixture
from srd2024.engine.store import RulesStore

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = ROOT / "examples" / "sessions" / "dm" / "lamplighters-vault.golden.dm-trace.json"

PARTY = [
    {"seat_id": "bram", "prefab_id": "bram", "seat": "human"},
    {"seat_id": "talia", "prefab_id": "talia", "seat": "human"},
    {"seat_id": "aldric", "prefab_id": "aldric", "seat": "human"},
]


def _dump(x: object) -> str:
    return json.dumps(x, sort_keys=True)


class _Base(unittest.TestCase):
    rules: RulesStore
    module: dict

    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()
        cls.module = load_fixture()

    def new(self, party=None, seed=7):
        return ex.new_session(self.module, copy.deepcopy(party or PARTY), seed, self.rules)

    def ok(self, state, intent):
        res = ex.step_exploration(state, intent, self.rules)
        self.assertEqual(res["status"], "ok", res["error"])
        return res

    def bad(self, state, intent):
        before = _dump(state)
        res = ex.step_exploration(state, intent, self.rules)
        self.assertEqual(res["status"], "invalid_intent")
        self.assertEqual(_dump(res["state"]), before)
        self.assertEqual(_dump(state), before)
        return res

    def wait(self, s, who):
        return self.ok(s, {"type": "wait", "actor_id": who})["state"]


class SessionSetupTests(_Base):
    def test_new_session_is_json_and_deterministic(self):
        a, b = self.new(), self.new()
        self.assertEqual(_dump(a), _dump(b))
        self.assertEqual(json.loads(json.dumps(a)), a)
        self.assertEqual(a["mode"], "exploration")
        self.assertEqual(a["event_id"], 1)
        hooks = [h["hook"] for h in a["hooks"]]
        self.assertIn("scene_enter", hooks)
        self.assertIn("party_status", hooks)
        enter = next(h for h in a["hooks"] if h["hook"] == "scene_enter")
        self.assertEqual(enter["payload"]["how"], "start")
        self.assertEqual(enter["payload"]["room_id"], "gatehouse")
        # The closed door hides the guardroom: no goblin in the start scene.
        self.assertEqual(enter["payload"]["visible_cast_ids"], [])

    def test_party_hp_comes_from_compiled_prefabs(self):
        s = self.new()
        self.assertEqual(s["carryover"]["bram"]["hp_max"], s["statblocks"]["bram"]["hp_max"])
        self.assertIn("thieves-tools", ex._inventory(s["objects"], "bram"))

    def test_bad_party_is_refused(self):
        with self.assertRaises(ValueError):
            self.new(party=[{"seat_id": "x", "prefab_id": "nobody", "seat": "human"}])
        with self.assertRaises(ValueError):
            self.new(party=PARTY + [{"seat_id": "extra", "prefab_id": "bram", "seat": "human"}])
        with self.assertRaises(ValueError):
            self.new(party=[{"seat_id": "a", "prefab_id": "bram", "seat": "robot"}])

    def test_llm_policy_is_refused(self):
        with self.assertRaises(ai_players.PolicyError):
            self.new(party=[{"seat_id": "a", "prefab_id": "bram", "seat": "ai", "policy": "llm"}])
        s = self.new(party=[{"seat_id": "a", "prefab_id": "bram", "seat": "ai"}])
        self.assertEqual(s["party"][0]["policy"], "heuristic")


class ExplorationTurnTests(_Base):
    def test_step_is_pure_and_rotates_turns(self):
        s = self.new()
        before = _dump(s)
        res = self.ok(s, {"type": "move", "actor_id": "bram", "to": {"x": 20, "y": 30}})
        self.assertEqual(_dump(s), before)
        s2 = res["state"]
        self.assertEqual(ex.active_actor(s2), "talia")
        self.assertEqual(s2["turn"], 2)
        self.assertEqual(res["events"][0]["type"], "moved")
        self.assertEqual(res["events"][0]["event_id"], 2)
        self.assertIn("bram", res["deltas"])
        self.bad(s2, {"type": "wait", "actor_id": "bram"})  # not bram's turn

    def test_closed_door_blocks_and_open_door_lets_through(self):
        s = self.new()
        s = self.ok(s, {"type": "move", "actor_id": "bram", "to": {"x": 20, "y": 30}})["state"]
        s = self.wait(self.wait(s, "talia"), "aldric")
        self.bad(s, {"type": "move", "actor_id": "bram", "to": {"x": 30, "y": 30}})
        res = self.ok(s, {"type": "interact", "actor_id": "bram", "object": {"actor_id": "bram", "object_id": "door-guard", "action": "open"}})
        self.assertEqual([h["hook"] for h in res["hooks"]][0], "object_used")
        s = self.wait(self.wait(res["state"], "talia"), "aldric")
        res = self.ok(s, {"type": "move", "actor_id": "bram", "to": {"x": 30, "y": 30}})
        self.assertEqual(res["mode"], "combat")
        hooks = [h["hook"] for h in res["hooks"]]
        self.assertEqual(hooks[:3], ["scene_enter", "encounter_start", "party_status"])

    def test_move_limits(self):
        s = self.new()
        self.bad(s, {"type": "move", "actor_id": "bram", "to": {"x": 15, "y": 35}})  # occupied by talia
        self.bad(s, {"type": "move", "actor_id": "bram", "to": {"x": 10, "y": 30}})  # no move
        self.bad(s, {"type": "move", "actor_id": "bram", "to": {"x": 0, "y": 30}})  # wall
        self.bad(s, {"type": "move", "actor_id": "bram", "to": {"x": 500, "y": 30}})  # out of bounds
        self.bad(s, {"type": "move", "actor_id": "bram", "to": {"x": 12, "y": 30}})  # off grid

    def test_talk_scout_and_retreat(self):
        s = self.new()
        self.bad(s, {"type": "talk", "actor_id": "bram", "target_id": "wren", "text": "hello"})  # unseen
        self.bad(s, {"type": "scout", "actor_id": "bram", "toward": "nowhere"})
        res = self.ok(s, {"type": "scout", "actor_id": "bram", "toward": "stair-up"})
        scene = [h for h in res["hooks"] if h["hook"] == "scene_enter"]
        self.assertTrue(scene and scene[0]["payload"]["how"] == "scout")
        s = res["state"]
        res = self.ok(s, {"type": "retreat", "actor_id": "talia", "exit_id": "stair-up"})
        self.assertEqual(res["hooks"][0]["hook"], "retreat")
        self.assertFalse(res["hooks"][0]["payload"]["complete"])
        s = res["state"]
        self.assertEqual(ex.active_actor(s), "aldric")
        s = self.ok(s, {"type": "retreat", "actor_id": "aldric", "exit_id": "stair-up"})["state"]
        res = self.ok(s, {"type": "retreat", "actor_id": "bram", "exit_id": "stair-up"})
        self.assertEqual(res["mode"], "ended")
        resolution = next(h for h in res["hooks"] if h["hook"] == "resolution")
        self.assertEqual(resolution["payload"]["outcome"], "retreat")
        self.assertEqual(resolution["payload"]["resolution_id"], "retreated")
        self.bad(res["state"], {"type": "wait", "actor_id": "bram"})

    def test_dm_hook_emit_records_without_changing_game_state(self):
        s = self.new()
        emit = {"hook": "arc_stage_changed", "scope": "dm", "payload": {"arc_id": "lamplighter-arc", "from_stage": "setup", "to_stage": "complication", "reason": "door-opened"}}
        res = ex.emit_dm_hook(s, emit)
        self.assertEqual(res["status"], "ok")
        s2 = res["state"]
        self.assertEqual(s2["event_id"], s["event_id"] + 1)
        for key in ("positions", "carryover", "objects", "cast", "mode", "turn", "active_index", "secrets", "visibility"):
            self.assertEqual(_dump(s2[key]), _dump(s[key]), key)
        self.assertEqual(s2["log"][-1]["kind"], "dm_hook")
        for bad in (
            {"hook": "resolution", "scope": "party", "payload": {}},
            {"hook": "arc_stage_changed", "scope": "everyone", "payload": {}},
            {"hook": "arc_stage_changed", "scope": "dm", "payload": {"arc_id": 3}},
            {"hook": "choice_prompt", "scope": "party", "payload": {"choice_id": "c", "prompt": "p", "options": [{"id": "a", "label": "A"}]}},
            {"hook": "choice_prompt", "scope": "viewer", "viewer_ids": ["ghost"], "payload": {"choice_id": "c", "prompt": "p", "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}]}},
            "nope",
        ):
            r = ex.emit_dm_hook(s, bad)
            self.assertEqual(r["status"], "invalid_intent", bad)
            self.assertEqual(_dump(r["state"]), _dump(s))
        # A DM hook is replayed from the log like any intent.
        tr = ex.build_trace(s2)
        self.assertTrue(ex.replay_exploration(tr, self.module, self.rules)["deterministic_match"])

    def test_party_wipe_ends_in_defeat(self):
        s = self.new()
        s = self.ok(s, {"type": "move", "actor_id": "bram", "to": {"x": 20, "y": 30}})["state"]
        s = self.wait(self.wait(s, "talia"), "aldric")
        s = self.ok(s, {"type": "interact", "actor_id": "bram", "object": {"actor_id": "bram", "object_id": "door-guard", "action": "open"}})["state"]
        s = self.wait(self.wait(s, "talia"), "aldric")
        s = self.ok(s, {"type": "move", "actor_id": "bram", "to": {"x": 30, "y": 30}})["state"]
        self.assertEqual(s["mode"], "combat")
        rigged = copy.deepcopy(s)
        for pid in ("bram", "talia", "aldric"):
            c = rigged["combat"]["state"]["combatants"][pid]
            c["hp"], c["alive"] = 0, False
        active = ex.active_actor(rigged)
        res = self.ok(rigged, {"type": "end_turn", "actor_id": active})
        self.assertEqual(res["mode"], "ended")
        resolution = next(h for h in res["hooks"] if h["hook"] == "resolution")
        self.assertEqual(resolution["payload"]["outcome"], "defeat")
        self.assertEqual(resolution["payload"]["resolution_id"], "party-fell")
        self.bad(s, {"type": "retreat", "actor_id": "bram", "exit_id": "stair-up"})  # v1 seam
        self.bad(s, {"type": "talk", "actor_id": "bram", "target_id": "wren", "text": "hi"})


class GoldenTraceTests(_Base):
    trace: dict

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.trace = ex.play_fixture_script(cls.rules)
        if os.environ.get("SRD_DM_REGEN_GOLDEN") == "1":  # maintainer switch after an intended change
            GOLDEN.write_text(json.dumps(cls.trace, indent=1, sort_keys=True) + "\n", encoding="utf-8")

    def _states(self):
        """Every state of the golden playthrough, in order, with each step's result."""
        s = ex.new_session(self.module, self.trace["party"], self.trace["seed"], self.rules)
        yield s, None
        for st in self.trace["steps"]:
            res = ex.step_exploration(s, st["intent"], self.rules) if st["kind"] == "intent" else ex.emit_dm_hook(s, st["emit"])
            self.assertEqual(res["status"], "ok")
            s = res["state"]
            yield s, res

    def test_committed_golden_trace_replays(self):
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        self.assertEqual(golden["kind"], "dm_exploration")
        self.assertEqual(golden["module_sha256"], ex.module_sha256(self.module))
        res = ex.replay_exploration(golden, self.module, self.rules)
        self.assertTrue(res["deterministic_match"], res)
        self.assertEqual(golden, json.loads(json.dumps(self.trace)), "play_fixture_script no longer reproduces the golden trace")

    def test_playthrough_covers_the_fixture(self):
        f = self.trace["final"]
        self.assertEqual(f["mode"], "ended")
        self.assertEqual(f["resolution"], {"resolution_id": "wren-handed-over", "outcome": "choice"})
        kinds = [s["intent"]["type"] for s in self.trace["steps"] if s["kind"] == "intent"]
        self.assertEqual([s["emit"]["hook"] for s in self.trace["steps"] if s["kind"] == "dm_hook"], ["choice_prompt"])
        for k in ("move", "interact", "talk", "choose", "attack", "end_turn"):
            self.assertIn(k, kinds)
        talk = next(s["intent"] for s in self.trace["steps"] if s["kind"] == "intent" and s["intent"]["type"] == "talk")
        self.assertEqual(talk["text"], "Who chained you here, and why?")

    def test_replay_detects_tampering(self):
        bad = copy.deepcopy(self.trace)
        bad["final"]["digest"] = "0" * 64
        self.assertFalse(ex.replay_exploration(bad, self.module, self.rules)["deterministic_match"])
        other = copy.deepcopy(self.module)
        other["title"] = "Changed"
        res = ex.replay_exploration(self.trace, other, self.rules)
        self.assertFalse(res["module_match"])
        self.assertFalse(res["deterministic_match"])

    def test_event_ids_monotonic_and_combat_wrapped(self):
        last = 1
        seen_combat = False
        hook_types = set()
        for s, res in self._states():
            if res is None:
                continue
            for ev in res["events"]:
                self.assertEqual(ev["event_id"], last + 1)
                last = ev["event_id"]
                seen_combat |= ev["mode"] == "combat"
            for h in res["hooks"]:
                self.assertIn(h["hook"], HOOK_TYPES)
                self.assertLessEqual(h["event_id"], last)
                hook_types.add(h["hook"])
        self.assertTrue(seen_combat)
        for h in ("scene_enter", "encounter_start", "secret_revealed", "object_used", "resolution", "party_status", "choice_prompt"):
            self.assertIn(h, hook_types)

    def test_combat_hand_off_carries_hp_and_removes_dead(self):
        prev = None
        for s, res in self._states():
            if prev is not None and prev["mode"] == "exploration" and s["mode"] == "combat":
                combs = s["combat"]["state"]["combatants"]
                for pid, co in prev["carryover"].items():
                    self.assertEqual(combs[pid]["hp"], co["hp"])
                self.assertEqual(sorted(c for c in combs if combs[c]["side"] == "enemy"), ["goblin-a", "goblin-b"])
            if prev is not None and prev["mode"] == "combat" and s["mode"] == "exploration":
                self.assertIsNone(s["combat"])
                self.assertTrue(all(s["cast"][g]["removed"] for g in ("goblin-a", "goblin-b")))
                self.assertEqual(s["encounters"]["guardroom-fight"], "won")
                # Damage taken in the fight stays with the party (golden seed: Bram ends hurt).
                self.assertLess(s["carryover"]["bram"]["hp"], s["carryover"]["bram"]["hp_max"])
                status = [h for h in res["hooks"] if h["hook"] == "party_status"][-1]["payload"]
                self.assertEqual(status["mode"], "exploration")
                self.assertEqual({m["id"]: m["hp"] for m in status["members"]}, {p: c["hp"] for p, c in s["carryover"].items()})
                mc = [e for e in res["events"] if e["type"] == "mode_changed"]
                self.assertEqual(mc[-1]["data"]["to"], "exploration")
            prev = s

    def test_leaks(self):
        """No player payload carries unseen enemies, hidden objects, unrevealed secrets or story text."""
        mod = self.module
        story = [mod["hook"]]
        story += [r["story"] for r in mod["rooms"] if r.get("story")]
        story += [t for o in mod["objects"] for t in (o.get("story") or {}).values()]
        story += [c["story"] for c in mod["cast"] if c.get("story")]
        story += [i["story"] for i in mod["items"] if i.get("story")]
        story += [r["text"] for r in mod["resolutions"] if r.get("text")]
        secret_text = {s["id"]: s["text"] for s in mod["secrets"]}
        hidden_objects = [o["id"] for o in mod["objects"] if o.get("hidden")]
        seen_by_party: set[str] = set()
        checked = 0
        for s, _res in self._states():
            table = ex.table_view(s)
            seen_by_party |= {t["id"] for t in table["map"]["tokens"]}
            payloads = [("table", table)] + [(p["id"], ex.player_view(s, p["id"])) for p in s["party"]]
            if _res is not None:
                payloads += [("hooks", [h for h in _res["hooks"] if h["scope"] == "party"])]
                payloads += [(f"delta:{v}", d) for v, d in _res["deltas"].items()]
            for who, payload in payloads:
                blob = json.dumps(payload)
                for txt in story + list(secret_text.values()):
                    self.assertNotIn(txt, blob, who)
                self.assertNotIn('"dc"', blob, who)
                self.assertNotIn('"object_hp"', blob, who)
                self.assertNotIn('"result_dm"', blob, who)
                for oid in hidden_objects:
                    self.assertNotIn(f'"{oid}"', blob, who)
                for sid in secret_text:
                    if sid not in s["secrets"]:
                        self.assertNotIn(sid, blob, who)
                for cid in ("goblin-a", "goblin-b", "wren"):
                    if cid not in seen_by_party:
                        self.assertNotIn(cid, blob, who)
                checked += 1
            for p in s["party"]:
                view = ex.player_view(s, p["id"])
                vis = {k for k, v in view["map"]["visibility"].items() if v == "visible"}
                for tok in view["map"]["tokens"]:
                    if tok["side"] != "party":
                        self.assertIn(f"{tok['pos']['x']},{tok['pos']['y']}", vis)
                        self.assertNotIn("hp", tok)
        self.assertGreater(checked, 300)
        # Before the door opens nobody has seen a goblin.
        start = ex.new_session(self.module, self.trace["party"], self.trace["seed"], self.rules)
        for p in start["party"]:
            blob = json.dumps(ex.player_view(start, p["id"]))
            self.assertNotIn("goblin", blob)
            self.assertNotIn("wren", blob)

    def test_narrator_setting_cannot_change_state(self):
        """The engine never reads narration: any narrator mode gives the same digest."""
        digests = set()
        for narrator in ("off", "offline", "broker"):
            s = ex.new_session(self.module, self.trace["party"], self.trace["seed"], self.rules)
            lines = []
            for st in self.trace["steps"]:
                res = ex.step_exploration(s, st["intent"], self.rules) if st["kind"] == "intent" else ex.emit_dm_hook(s, st["emit"])
                if narrator != "off":  # a narrator reads hooks and writes text, which nothing feeds back
                    for h in res["hooks"]:
                        lines.append(f"[{narrator}] {h['hook']} @ {h['event_id']}")
                        h["payload"]["narration"] = lines[-1]  # even mutating the returned hook copy
                s = res["state"]
            digests.add(ex.session_digest(s))
        self.assertEqual(len(digests), 1)


class FixRound1Tests(_Base):
    """CTO I1 review round 1: MF1, MF3, MF4, MF6 and player-safe errors."""

    def _to_combat(self, module=None):
        s = ex.new_session(module or self.module, copy.deepcopy(PARTY), 7, self.rules)
        for intent in (
            {"type": "move", "actor_id": "bram", "to": {"x": 20, "y": 30}},
            {"type": "wait", "actor_id": "talia"},
            {"type": "wait", "actor_id": "aldric"},
            {"type": "interact", "actor_id": "bram", "object": {"actor_id": "bram", "object_id": "door-guard", "action": "open"}},
            {"type": "wait", "actor_id": "talia"},
            {"type": "wait", "actor_id": "aldric"},
            {"type": "move", "actor_id": "bram", "to": {"x": 30, "y": 30}},
        ):
            s = self.ok(s, intent)["state"]
        self.assertEqual(s["mode"], "combat")
        return s

    def test_choice_prompt_comes_only_from_the_dm(self):
        s = self.new()
        self.bad(s, {"type": "choose", "actor_id": "bram", "choice_id": "wren-fate", "option_id": "free"})
        good = ex.choice_prompt_emit(self.module, "wren-fate")
        for bad in (
            {**good, "payload": {**good["payload"], "choice_id": "made-up"}},
            {**good, "payload": {**good["payload"], "options": good["payload"]["options"][:2]}},
            {**good, "payload": {**good["payload"], "options": [{"id": "free", "label": "Kill everyone"}] + good["payload"]["options"][1:]}},
            {**good, "scope": "dm"},
        ):
            r = ex.emit_dm_hook(s, bad)
            self.assertEqual(r["status"], "invalid_intent", bad)
            self.assertIsNone(r["state"]["open_choice"])
        r = ex.emit_dm_hook(s, good)
        self.assertEqual(r["status"], "ok")
        s2 = r["state"]
        view = ex.player_view(s2, "talia")
        self.assertEqual(view["open_choice"]["choice_id"], "wren-fate")
        res = self.ok(s2, {"type": "choose", "actor_id": "bram", "choice_id": "wren-fate", "option_id": "free"})
        self.assertEqual(res["mode"], "ended")
        self.assertEqual(ex.emit_dm_hook(res["state"], good)["status"], "invalid_intent")

    def test_engine_never_emits_choice_prompt(self):
        trace = ex.play_fixture_script(self.rules)
        s = ex.new_session(self.module, trace["party"], trace["seed"], self.rules)
        self.assertNotIn("choice_prompt", [h["hook"] for h in s["hooks"]])
        for st in trace["steps"]:
            if st["kind"] == "intent":
                res = ex.step_exploration(s, st["intent"], self.rules)
                self.assertNotIn("choice_prompt", [h["hook"] for h in res["hooks"]])
            else:
                res = ex.emit_dm_hook(s, st["emit"])
            s = res["state"]

    def test_secret_fallback_at_the_choice_without_chest_or_talk(self):
        s = self.new()
        r = ex.emit_dm_hook(s, ex.choice_prompt_emit(self.module, "wren-fate"))
        reveals = [h for h in r["hooks"] if h["hook"] == "secret_revealed"]
        self.assertEqual(sorted(h["payload"]["secret_id"] for h in reveals), ["ledger-debt", "wren-confession"])
        self.assertTrue(all(h["payload"]["source"] == "scene" and h["scope"] == "party" for h in reveals))
        for p in PARTY:
            self.assertEqual(ex.player_view(r["state"], p["seat_id"])["known_secrets"], ["ledger-debt", "wren-confession"])
        res = self.ok(r["state"], {"type": "choose", "actor_id": "bram", "choice_id": "wren-fate", "option_id": "leave"})
        self.assertNotIn("secret_revealed", [h["hook"] for h in res["hooks"]])

    def test_enter_room_fallback_never_double_fires(self):
        mod = copy.deepcopy(self.module)
        sec = next(x for x in mod["secrets"] if x["id"] == "ledger-debt")
        sec["fallback"] = {"trigger": "enter_room", "room": "gatehouse"}
        s = ex.new_session(mod, copy.deepcopy(PARTY), 7, self.rules)
        start = [h for h in s["hooks"] if h["hook"] == "secret_revealed"]
        self.assertEqual([(h["payload"]["secret_id"], h["payload"]["source"]) for h in start], [("ledger-debt", "scene")])
        s = self.ok(s, {"type": "move", "actor_id": "bram", "to": {"x": 15, "y": 30}})["state"]  # still in the gatehouse
        self.assertEqual(sum(h["hook"] == "secret_revealed" for h in s["hooks"]), 1)
        r = ex.emit_dm_hook(s, ex.choice_prompt_emit(mod, "wren-fate"))
        self.assertEqual([h["payload"]["secret_id"] for h in r["hooks"] if h["hook"] == "secret_revealed"], ["wren-confession"])

    def test_endings_and_on_victory(self):
        mod = copy.deepcopy(self.module)
        mod["endings"]["on_defeat"] = "party-fell"
        s = self._to_combat(mod)
        won = copy.deepcopy(s)
        for g in ("goblin-a", "goblin-b"):
            c = won["combat"]["state"]["combatants"][g]
            c["hp"], c["alive"] = 0, False
        res = self.ok(won, {"type": "end_turn", "actor_id": ex.active_actor(won)})
        self.assertEqual(res["mode"], "exploration")  # no on_victory: keep exploring
        mod["encounters"][0]["on_victory"] = "wren-freed"
        s = self._to_combat(mod)
        won = copy.deepcopy(s)
        for g in ("goblin-a", "goblin-b"):
            c = won["combat"]["state"]["combatants"][g]
            c["hp"], c["alive"] = 0, False
        st = self.ok(won, {"type": "end_turn", "actor_id": ex.active_actor(won)})["state"]
        self.assertEqual(st["mode"], "ended")
        self.assertEqual(st["resolution"], {"resolution_id": "wren-freed", "outcome": "choice"})

    def test_last_pc_dropping_keeps_combat_running_for_death_saves(self):
        """CTO MF1: all PCs at 0 HP is not the end; the engine keeps the fight for death saves."""
        s = self._to_combat()
        for seat in s["party"]:
            seat["seat"], seat["policy"] = "ai", "heuristic"
        cs = s["combat"]["state"]
        for cid, c in cs["combatants"].items():
            if c["side"] == "party":
                c["hp"] = 1
                for r in (c.get("class_resources") or {}).values():
                    r["remaining"] = 0  # no Second Wind / Lay on Hands to climb back
                if isinstance(c.get("spellcasting"), dict):
                    c["spellcasting"]["slots"] = {k: 0 for k in c["spellcasting"].get("slots") or {}}
            else:
                c["hp"] = c["hp_max"] = 200  # goblins outlast the party
        party = [c for c in cs["combatants"] if cs["combatants"][c]["side"] == "party"]
        s["combat"]["max_rounds"] = 20  # let the engine, not our timeout, end it

        def conscious(st):
            cc = st["combat"]["state"]["combatants"]
            return [p for p in party if cc[p]["alive"] and cc[p]["hp"] > 0]

        dropped = None
        for _ in range(400):
            before = s
            run = ai_players.run_ai_turns(s, self.rules, max_steps=1)
            self.assertEqual(run["steps"], 1)
            s = run["state"]
            if conscious(before) and s["mode"] == "combat" and not conscious(s):
                dropped = (before, run["results"][0], s)
                break
        self.assertIsNotNone(dropped, "no goblin hit dropped the last PC")
        before, res, s = dropped
        attacker = ex.active_actor(before)
        self.assertEqual(s["combat"]["state"]["combatants"][attacker]["side"], "enemy")
        self.assertEqual(s["mode"], "combat")
        self.assertIsNone(s["resolution"])
        self.assertNotIn("resolution", [h["hook"] for h in res["hooks"]])
        self.assertEqual(s["combat"]["state"]["status"], "active")
        self.assertEqual(ex.active_actor(s), attacker)  # the attacker's turn isn't cut short
        events: list = []
        run = ai_players.run_ai_turns(s, self.rules, max_steps=400)
        events = run["events"]
        self.assertIn("death_save", [e["type"] for e in events])
        for e in events:
            if e["type"] == "death_save":
                self.assertIn(e["actor_id"], party)
        end = run["state"]
        if end["mode"] == "ended":
            reason = [h for h in run["hooks"] if h["hook"] == "resolution"][-1]["payload"]["summary_facts"]["reason"]
            if reason == "party_down":  # only the engine's own encounter_ended ends it this way
                self.assertIn("encounter_ended", [e["type"] for e in events])
            else:  # stable PCs at 0 HP and goblins that don't finish them: the round timeout
                self.assertEqual(reason, "max_rounds")
            self.assertEqual(end["resolution"], {"resolution_id": self.module["endings"]["on_defeat"], "outcome": "defeat"})
        else:  # a PC stabilized or rose; the session goes on
            self.assertIn(end["mode"], ("combat", "exploration"))

    def test_refusal_errors_name_no_one(self):
        s = self._to_combat()
        names = [c["id"] for c in self.module["cast"]] + [c["name"] for c in self.module["cast"]] + [o["id"] for o in self.module["objects"]]
        active = ex.active_actor(s)
        other = next(p for p in ("bram", "talia", "aldric") if p != active)
        res = self.bad(s, {"type": "end_turn", "actor_id": other})
        self.assertEqual(res["error"], "It isn't your turn.")
        res = self.bad(s, {"type": "attack", "actor_id": active, "target_id": "goblin-a", "weapon": "no-such-weapon"})
        for n in names:
            self.assertNotIn(n, res["error"])
        e = self.new()
        self.assertEqual(self.bad(e, {"type": "wait", "actor_id": "talia"})["error"], "It isn't your turn.")

    def test_lever_link_reaches_players_only_through_sight(self):
        trace = ex.play_fixture_script(self.rules)
        s = ex.new_session(self.module, trace["party"], trace["seed"], self.rules)
        found = False
        for st in trace["steps"]:
            res = ex.step_exploration(s, st["intent"], self.rules) if st["kind"] == "intent" else ex.emit_dm_hook(s, st["emit"])
            s = res["state"]
            pulled = any(
                e["type"] == "object_result" and e["data"]["result"]["object_id"] == "lever-01" and e["data"]["result"]["success"]
                for e in res["events"]
            )
            if not pulled:
                continue
            found = True
            vis = ex._vis_of(s)
            door = next(o for o in self.module["objects"] if o["id"] == "vault-door")["pos"]
            party_hooks = [h for h in res["hooks"] if h["scope"] == "party"]
            self.assertNotIn("vault-door", json.dumps(party_hooks))
            dm_copy = [h for h in res["hooks"] if h["hook"] == "object_used" and h["scope"] == "dm"]
            self.assertEqual(dm_copy[0]["payload"]["result_dm"]["linked_effects"][0]["object_id"], "vault-door")
            for p in s["party"]:
                sees = vis.can_see(p["id"], door)
                view = ex.player_view(s, p["id"])
                blob = json.dumps({"view": view, "delta": res["deltas"].get(p["id"])})
                known = [o for o in view["map"]["objects"] if o["id"] == "vault-door"]
                if not sees:
                    self.assertTrue(all(o["state"] == "barred" for o in known), p["id"])
                    self.assertNotIn('"locked"', blob)
        self.assertTrue(found)


class DMHookBoundaryTests(_Base):
    """CTO round 2 MF1: DM hook payloads are typed facts only; no text rides along."""

    def _good_arc(self):
        return {"hook": "arc_stage_changed", "scope": "party", "payload": {"arc_id": "lamplighter-arc", "from_stage": "setup", "to_stage": "complication", "reason": "door-opened"}}

    def _texts(self):
        mod = self.module
        out = [mod["hook"]] + [x["text"] for x in mod["secrets"]] + [x["text"] for x in mod["resolutions"] if x.get("text")]
        out += [x["story"] for k in ("rooms", "cast", "items") for x in mod[k] if x.get("story")]
        out += [t for o in mod["objects"] for t in (o.get("story") or {}).values()]
        return out

    def _assert_no_text(self, state):
        blobs = [json.dumps(ex.player_view(state, p["id"])) for p in state["party"]] + [json.dumps(ex.table_view(state))]
        for t in self._texts():
            for b in blobs:
                self.assertNotIn(t, b)

    def test_cto_repro_is_refused(self):
        s = self.new()
        secret = next(x["text"] for x in self.module["secrets"] if x["id"] == "wren-confession")
        emit = self._good_arc()
        emit["payload"] = {**emit["payload"], "from_stage": 3, "leak": secret}
        before = _dump(s)
        res = ex.emit_dm_hook(s, emit)
        self.assertEqual(res["status"], "invalid_intent")
        self.assertEqual(res["error"], ex.DM_HOOK_REFUSED)
        self.assertTrue(res["dm_error"])
        self.assertEqual(_dump(res["state"]), before)
        self.assertNotIn(secret, json.dumps(ex.player_view(res["state"], "bram")))
        self.assertEqual(ex.player_view(res["state"], "bram")["known_secrets"], [])
        self.assertEqual(ex.emit_dm_hook(s, self._good_arc())["status"], "ok")
        for bad in (
            {"arc_id": "other-arc"},
            {"to_stage": "nowhere"},
            {"from_stage": "nowhere"},
            {"reason": "Wren lit the false lamps"},
            {"reason": "x" * 65},
        ):
            e = self._good_arc()
            e["payload"].update(bad)
            self.assertEqual(ex.emit_dm_hook(s, e)["status"], "invalid_intent", bad)
        e = self._good_arc()
        del e["payload"]["from_stage"]
        self.assertEqual(ex.emit_dm_hook(s, e)["status"], "ok")
        cp = ex.choice_prompt_emit(self.module, "wren-fate")
        for bad in ({"prompt": cp["payload"]["prompt"] + " " + secret}, {"note": "x"}, {"for_actor_ids": [secret]}):
            e = copy.deepcopy(cp)
            e["payload"].update(bad)
            self.assertEqual(ex.emit_dm_hook(s, e)["status"], "invalid_intent", bad)

    def test_only_exact_stage_ids_skip_the_text_filter(self):
        """#245: DM text that contains stage ids must not block those stages, and nothing else gets through."""
        filtered = "payload carries module secret or story text"
        mod = copy.deepcopy(self.module)
        mod["arc"]["stages"] += [{"id": "the-long-reckoning", "name": "Reckoning"}]
        mod["hook"] = "One complication, the-long-reckoning, an undeclared-word and COMPLICATIONS. The killer-was-the-guildmaster."
        s = ex.new_session(mod, PARTY, 7, self.rules)

        def emit(scope="party", **over):
            payload = {"arc_id": "lamplighter-arc", "from_stage": "setup", "to_stage": "complication", "reason": "complication", **over}
            return ex.emit_dm_hook(s, {"hook": "arc_stage_changed", "scope": scope, "payload": payload})

        for ok in (
            {},  # (i) reason == to_stage == a declared id
            {"reason": "door-opened"},  # no exemption needed: an undeclared reason that isn't DM text
            {"from_stage": "complication", "to_stage": "choice", "reason": "choice"},  # leaving complication
            {"from_stage": "complication", "to_stage": "the-long-reckoning", "reason": "the-long-reckoning"},
        ):
            with self.subTest(ok=ok):
                res = emit(**ok)
                self.assertEqual(res["status"], "ok", res.get("dm_error"))
        for scope in ("party", "dm"):
            for bad in (
                {"to_stage": "choice"},  # (ii) reason is a declared id, but not this hook's to_stage
                {"reason": "the-long-reckoning"},  # (ii)
                {"reason": "undeclared-word"},  # (iii)
                {"to_stage": "undeclared-word", "reason": "undeclared-word"},  # equal, but not declared
                {"reason": "complications"},  # only a substring matches
                {"reason": "Complication"},  # only equal when case is ignored
                {"to_stage": "Complication", "reason": "Complication"},
                {"reason": "killer-was-the-guildmaster"},  # (iv) DM text in reason...
                {"arc_id": "killer-was-the-guildmaster"},  # ...or in any other field
                {"arc_id": "complication"},  # a stage id is exempt only in a stage field
                {"from_stage": "undeclared-word"},
                {"from_stage": "killer-was-the-guildmaster"},
                {"from_stage": ["complication"]},
            ):
                with self.subTest(scope=scope, bad=bad):
                    res = emit(scope, **bad)
                    self.assertEqual((res["status"], res["error"], res["dm_error"]), ("invalid_intent", ex.DM_HOOK_REFUSED, filtered))
                    self.assertEqual(_dump(res["state"]), _dump(s))

        # An undeclared to_stage is refused on its own, so check directly that it doesn't exempt reason.
        both = {"to_stage": "undeclared-word", "reason": "undeclared-word"}
        self.assertEqual(ex._without_stage_ids(both, {"complication"}), both)

    def test_choice_prompt_is_party_wide_only(self):
        s = self.new()
        good = ex.choice_prompt_emit(self.module, "wren-fate")
        for bad in ({"scope": "viewer", "viewer_ids": ["bram"]}, {"scope": "viewer", "viewer_ids": ["bram", "talia", "aldric"]}, {"scope": "dm"}, {"viewer_ids": ["bram"]}):
            with self.subTest(bad=bad):
                res = ex.emit_dm_hook(s, {**copy.deepcopy(good), **bad})
                self.assertEqual((res["status"], res["error"]), ("invalid_intent", ex.DM_HOOK_REFUSED))
                self.assertIn("party-wide", res["dm_error"])
                self.assertEqual(_dump(res["state"]), _dump(s))
                self.assertIsNone(ex.player_view(res["state"], "talia")["open_choice"])
        self.assertEqual(ex.emit_dm_hook(s, good)["status"], "ok")

    def test_fuzz_party_and_viewer_payloads(self):
        rng = random.Random(2282)
        s = self.new()
        texts = self._texts()
        junk = [None, 3, 2.5, True, [], {}, "slug", "setup", "Setup", "x" * 5000, ["a", 1], {"k": "v"}]
        for i in range(500):
            hook = rng.choice(["arc_stage_changed", "choice_prompt"])
            base = copy.deepcopy(self._good_arc() if hook == "arc_stage_changed" else ex.choice_prompt_emit(self.module, "wren-fate"))
            base["scope"] = rng.choice(["party", "viewer", "dm", "everyone"])
            if base["scope"] == "viewer":
                base["viewer_ids"] = rng.choice([["bram"], ["talia", "aldric"], ["ghost"], "bram"])
            pl = base["payload"]
            for _ in range(rng.randint(0, 3)):
                op = rng.random()
                key = rng.choice(list(pl) + ["leak", "note", "text", "story"])
                t = rng.choice(texts)
                if op < 0.35:
                    pl[key] = rng.choice(junk)
                elif op < 0.7:
                    cut = rng.randint(0, max(0, len(t) - 12))
                    val = rng.choice([t, t.upper(), t[cut : cut + 12], "fyi: " + t[cut : cut + 20]])
                    pl[key] = val if rng.random() < 0.7 else [val]
                else:
                    pl.pop(key, None)
            res = ex.emit_dm_hook(s, base)
            self.assertIn(res["status"], ("ok", "invalid_intent"))
            if res["status"] == "invalid_intent":
                self.assertEqual(_dump(res["state"]), _dump(s))
                self.assertEqual(res["error"], ex.DM_HOOK_REFUSED)
                self.assertFalse(str(res.get("dm_error")).startswith("engine_error"), (base, res.get("dm_error")))
            else:
                self._assert_no_text(res["state"])
                if hook == "arc_stage_changed" and rng.random() < 0.5:
                    s = res["state"]  # keep some accepted hooks in the history
        self._assert_no_text(s)


class AIPlayerTests(_Base):
    def test_ai_party_plays_to_a_resolution(self):
        party = [dict(p, seat="ai") for p in PARTY]
        s = self.new(party=party, seed=3)
        run = ai_players.run_ai_turns(s, self.rules, max_steps=200)
        self.assertEqual(run["stopped"], "max_steps")  # no DM: nobody prompts the choice
        s = run["state"]
        self.assertIn("vault", s["rooms_visited"])
        self.assertIsNone(s["open_choice"])
        s = ex.emit_dm_hook(s, ex.choice_prompt_emit(self.module, "wren-fate"))["state"]
        run = ai_players.run_ai_turns(s, self.rules, max_steps=50)
        self.assertEqual(run["stopped"], "ended")
        self.assertEqual(run["state"]["resolution"]["outcome"], "choice")

    def test_ai_stops_for_human_seat_and_reads_only_its_view(self):
        party = [dict(PARTY[0], seat="ai"), PARTY[1], dict(PARTY[2], seat="ai")]
        s = self.new(party=party)
        run = ai_players.run_ai_turns(s, self.rules, max_steps=50)
        self.assertEqual(run["stopped"], "human_turn")
        self.assertEqual(ex.active_actor(run["state"]), "talia")
        view = ex.player_view(s, "bram")
        a = ai_players.choose_exploration_intent(view, "bram")
        self.assertEqual(a, ai_players.choose_exploration_intent(copy.deepcopy(view), "bram"))
        self.assertEqual(a["actor_id"], "bram")
        # The AI only gets the view; no state keys leak into its input.
        self.assertNotIn("module", view)

    def test_ai_answers_open_choice_with_first_option(self):
        view = {
            "open_choice": {"choice_id": "c1", "prompt": "?", "options": [{"id": "x", "label": "X"}, {"id": "y", "label": "Y"}], "for_actor_ids": []},
            "map": {"tokens": [], "tiles": [], "visibility": {}, "objects": [], "bounds": {"min_x": 0, "min_y": 0, "max_x": 10, "max_y": 10}},
        }
        self.assertEqual(ai_players.choose_exploration_intent(view, "a"), {"type": "choose", "actor_id": "a", "choice_id": "c1", "option_id": "x"})


class IntentEvalTests(_Base):
    """S4: typed intents -> expected engine outcome (accepted, or rejected with a reason)."""

    # (where, intent, status, reason substring). "near" = Bram beside the barred vault door.
    TABLE = [
        ("start", {"type": "wait", "actor_id": "bram"}, "ok", None),
        ("start", {"type": "move", "actor_id": "bram", "to": {"x": 20, "y": 30}}, "ok", None),
        ("start", {"type": "move", "actor_id": "bram", "to": {"x": 60, "y": 30}}, "invalid_intent", "blocked"),
        ("start", {"type": "move", "actor_id": "talia", "to": {"x": 20, "y": 30}}, "invalid_intent", "turn"),
        ("start", {"type": "interact", "actor_id": "bram", "object": {"actor_id": "bram", "object_id": "door-guard", "action": "open"}}, "invalid_intent", "out_of_reach"),
        ("start", {"type": "interact", "actor_id": "bram", "object": {"actor_id": "bram", "object_id": "chest-01", "action": "open"}}, "invalid_intent", "unknown_object"),  # never seen
        ("start", {"type": "interact", "actor_id": "bram", "object": {"actor_id": "bram", "object_id": "nope", "action": "open"}}, "invalid_intent", "unknown_object"),
        ("near", {"type": "interact", "actor_id": "bram", "object": {"actor_id": "bram", "object_id": "vault-door", "action": "pick"}}, "invalid_intent", "barred"),
        ("near", {"type": "interact", "actor_id": "bram", "object": {"actor_id": "bram", "object_id": "vault-door", "action": "fly"}}, "invalid_intent", "bad_action"),
        ("start", {"type": "talk", "actor_id": "bram", "target_id": "goblin-a", "text": "hi"}, "invalid_intent", "can't see"),
        ("start", {"type": "talk", "actor_id": "bram", "target_id": "wren", "text": "x" * (TALK_TEXT_MAX + 1)}, "invalid_intent", "longer"),
        ("start", {"type": "choose", "actor_id": "bram", "choice_id": "wren-fate", "option_id": "free"}, "invalid_intent", "no open choice"),
        ("start", {"type": "scout", "actor_id": "bram", "toward": "guardroom"}, "ok", None),
        ("start", {"type": "retreat", "actor_id": "bram", "exit_id": "stair-up"}, "ok", None),
        ("start", {"type": "retreat", "actor_id": "bram", "exit_id": "nowhere"}, "invalid_intent", "doesn't leave"),
        ("start", {"type": "attack", "actor_id": "bram", "target_id": "goblin-a"}, "invalid_intent", "unknown exploration intent"),
        ("start", {"type": "dance", "actor_id": "bram"}, "invalid_intent", "unknown exploration intent"),
    ]

    def test_table(self):
        start = self.new()
        near = self.ok(start, {"type": "move", "actor_id": "bram", "to": {"x": 10, "y": 25}})["state"]
        near = self.wait(self.wait(near, "talia"), "aldric")
        states = {"start": start, "near": near}
        for where, intent, status, reason in self.TABLE:
            res = ex.step_exploration(states[where], intent, self.rules)
            self.assertEqual(res["status"], status, (intent, res["error"]))
            if reason:
                self.assertIn(reason, res["error"], intent)
        rej = ex.step_exploration(near, self.TABLE[7][1], self.rules)["rejection"]
        self.assertEqual(rej["reason"], "barred")


class FuzzTests(_Base):
    def test_malformed_intents_never_raise_or_change_state(self):
        rng = random.Random(220)
        s = self.new()
        before = _dump(s)
        junk_values = [None, 1, -5, 3.5, True, "", "x" * 5000, [], {}, {"x": "1", "y": 2}, {"x": 7, "y": 7}, ["a"], "\x00‮"]
        types = list(ex.EXPLORATION_INTENTS) + ["attack", "end_turn", "start_encounter", "", None, 7]
        actors = ["bram", "talia", "aldric", "goblin-a", "wren", "", None, 3, "x" * 100]
        cases = [None, 3, "move", [], {"type": None}]
        for _ in range(400):
            intent = {"type": rng.choice(types), "actor_id": rng.choice(actors)}
            for key in ("to", "target_id", "text", "object", "toward", "choice_id", "option_id", "exit_id"):
                if rng.random() < 0.5:
                    intent[key] = rng.choice(junk_values)
            if rng.random() < 0.2:
                intent["object"] = {"actor_id": rng.choice(actors), "object_id": rng.choice(junk_values + ["door-guard"]), "action": rng.choice(junk_values + ["open"])}
            cases.append(intent)
        for intent in cases:
            res = ex.step_exploration(s, intent, self.rules)
            if res["status"] == "ok":
                # Only a well-formed intent for the active actor may pass.
                self.assertEqual(intent.get("actor_id"), "bram", intent)
                continue
            self.assertEqual(res["status"], "invalid_intent")
            self.assertFalse(str(res["error"]).startswith("engine_error"), (intent, res["error"]))
            self.assertEqual(_dump(res["state"]), before)
        self.assertEqual(_dump(s), before)
        self.assertEqual(ex.step_exploration("not a state", {"type": "wait"}, self.rules)["status"], "invalid_intent")


if __name__ == "__main__":
    unittest.main()
