"""Template narrator (#238) and first-time-only `secrets_revealed` (#234)."""

from __future__ import annotations

import copy
import io
import json
import random
import unicodedata
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from typing import Any
from unittest import mock

from srd2024.arena.web_server import build_parser
from srd2024.dm import director
from srd2024.dm import exploration as ex
from srd2024.dm import narration as nar
from srd2024.dm import web as dmweb
from srd2024.dm.contracts import HOOK_TYPES, NARRATION_TEXT_MAX, NarrationLine, NarrationRequest, hook_fact_keys, tile_id
from srd2024.dm.module import load_fixture
from srd2024.dm.visibility import VisibilityService
from srd2024.dm.web import DMGame, ExplorationEngine, events_for_viewer, hooks_for_viewer
from srd2024.engine.store import RulesStore
from tests import test_dm_web as webtests

RULES = RulesStore()
SEATS = [
    {"seat_id": "bram", "prefab_id": "bram", "seat": "human"},
    {"seat_id": "talia", "prefab_id": "talia", "seat": "human"},
    {"seat_id": "aldric", "prefab_id": "aldric", "seat": "ai"},
]


def view(**over: Any) -> dict[str, Any]:
    out = {
        "viewer_id": "bram",
        "event_id": 99,
        "party": [{"id": "bram", "name": "Bram"}, {"id": "talia", "name": "Talia"}],
        "known_secrets": ["sec-1", "sec-2"],
        "map": {
            "tokens": [{"id": "gob-1", "name": "Goblin", "side": "enemy"}, {"id": "npc-1", "name": "Wren", "side": "neutral"}],
            "objects": [{"id": "obj-1", "name": "oak door"}],
            "tiles": [{"id": "5,5", "room_id": "room-1"}],
        },
    }
    out.update(over)
    return out


RESULT = {
    "event_id": 5, "actor_id": "bram", "object_id": "obj-1", "action": "pull_free", "success": True,
    "state_before": "closed", "state_after": "open", "rolls": [], "damage": 3, "broke": False,
    "secrets_revealed": ["sec-1"], "items_transferred": [{"item_id": "item-x", "from_id": "obj-1", "to_id": "bram"}], "noise": True,
}  # fmt: skip
PAYLOADS: dict[str, dict[str, Any]] = {
    "scene_enter": {"room_id": "room-1", "room_name": "Gatehouse", "entered_by": ["bram"], "how": "start", "visible_tile_ids": ["5,5"], "visible_object_ids": ["obj-1", "obj-hid"], "visible_cast_ids": ["npc-1", "npc-hid"], "first_visit": True},
    "encounter_start": {"encounter_id": "enc-1", "room_id": "room-1", "trigger": "enter_room", "party_ids": ["bram"], "enemy_ids": ["gob-1", "gob-hid"]},
    "secret_revealed": {"secret_id": "sec-1", "revealed_to": ["bram"], "source": "talk", "source_id": "npc-1"},
    "object_used": {"result": RESULT},
    "arc_stage_changed": {"arc_id": "arc-1", "from_stage": "setup", "to_stage": "complication", "reason": "the-killer-is-wren"},
    "choice_prompt": {"choice_id": "ch-1", "prompt": "What now?", "options": [{"id": "opt-1", "label": "Free her"}], "for_actor_ids": ["bram"]},
    "resolution": {"resolution_id": "res-1", "outcome": "choice", "summary_facts": {"choice_id": "ch-1", "option_id": "opt-1", "event_id": 9}},
    "retreat": {"actor_ids": ["bram"], "via_exit": "exit-1", "from_room": "room-1", "complete": True},
    "party_status": {"members": [{"id": "bram", "name": "Bram", "down": True, "dead": False}], "mode": "combat", "room_id": "room-1"},
}
EXPECTED = {
    "scene_enter": "The adventure opens: Gatehouse. In view: Wren and oak door.",
    "encounter_start": "Combat begins! In view: Goblin.",
    "secret_revealed": "Talking with Wren brings a secret to light.",
    "object_used": "Bram tries to pull free the oak door. It works. It takes damage. It is now open. Bram takes an item. It makes noise.",
    "arc_stage_changed": "The stakes rise.",
    "choice_prompt": "A choice lies before the party. What now?",
    "resolution": "The choice is made: Free her. The adventure ends.",
    "retreat": "Bram left through an exit. Everyone still conscious has now left.",
    "party_status": "Bram is down.",
}


def hook(name: str, event_id: int = 5, **over: Any) -> dict[str, Any]:
    out = {"hook": name, "event_id": event_id, "scope": "party", "payload": copy.deepcopy(PAYLOADS[name])}
    out.update(over)
    return out


class TemplateTests(unittest.TestCase):
    def one(self, h: dict[str, Any], v: dict[str, Any] | None = None, **kw: Any) -> str:
        labels = {"ch-1\nopt-1": "Free her"}
        return nar.narrate_request(nar.build_request(h, "bram", **kw), nar.ViewNames(v or view()), labels)["text"]

    def test_every_hook_type_has_its_line_and_frozen_shapes(self) -> None:
        self.assertEqual(set(nar.TEMPLATES), set(HOOK_TYPES))
        for name in HOOK_TYPES:
            req = nar.build_request(hook(name), "bram", index=2)
            self.assertEqual(set(req), NarrationRequest.__required_keys__ | NarrationRequest.__optional_keys__)
            self.assertLessEqual(set(req["facts"]), hook_fact_keys(name) - {"result_dm"})
            line = nar.narrate_request(req, nar.ViewNames(view()), {"ch-1\nopt-1": "Free her"})
            self.assertEqual(set(line), NarrationLine.__required_keys__)
            self.assertEqual(line["text"], EXPECTED[name])
            self.assertEqual((line["event_id"], line["source"], line["audience"], line["viewer_ids"]), (5, "offline", "viewer", ["bram"]))
            again = nar.narrate_request(nar.build_request(hook(name), "bram", index=2), nar.ViewNames(view()), {"ch-1\nopt-1": "Free her"})
            self.assertEqual(json.dumps(line), json.dumps(again))

    def test_unseen_names_are_generic_and_ids_never_print(self) -> None:
        blind = view(party=[], map={})
        for name in HOOK_TYPES:
            for v in (view(), blind):
                text = self.one(hook(name), v)
                self.assertTrue(text)
                for ident in ("-hid", "obj-1", "gob-1", "npc-1", "room-1", "sec-1", "res-1", "exit-1", "enc-1", "item-x", "killer"):
                    self.assertNotIn(ident, text, name)
                if v is blind:
                    for shown in ("Gatehouse", "Goblin", "Wren", "Bram", "oak", "now open", "pull"):
                        self.assertNotIn(shown, text, name)

    def test_outcomes_are_only_what_the_hook_says(self) -> None:
        h = hook("object_used")
        h["payload"]["result"].update(success=False, state_after="closed", damage=0, items_transferred=[], noise=False)
        self.assertEqual(self.one(h), "Bram tries to pull free the oak door. It doesn't work.")
        h["payload"]["result"].update(success=True, damage=4, broke=True, state_after="broken")
        self.assertEqual(self.one(h), "Bram tries to pull free the oak door. It works. It takes damage. It breaks.")
        h = hook("resolution")
        for outcome in ("victory", "defeat", "retreat"):
            h["payload"].update(outcome=outcome, summary_facts={"reason": "party_down"})
            self.assertEqual(self.one(h).split(",")[0].rstrip("."), f"The adventure ends in {outcome}")
        h = hook("retreat")
        h["payload"].update(complete=False, via_exit=None)
        self.assertEqual(self.one(h), "Bram retreated.")

    def test_untrusted_strings_are_plain_text_and_capped(self) -> None:
        nasty = "<img src=x>\x00\x1b[31m‮\ud800 A\nB C" + "z" * 5000
        h = hook("choice_prompt")
        h["payload"]["prompt"] = nasty
        for cap in (0, 1, 2, 40, NARRATION_TEXT_MAX, 10**9):
            text = self.one(h, max_chars=cap)
            self.assertLessEqual(len(text), min(cap, NARRATION_TEXT_MAX))
            self.assertFalse(any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") or c in "<>" for c in text))
        req = nar.build_request(h, "bram")
        for cap in (None, "9", True, 1.5):
            req["max_chars"] = cap  # type: ignore[typeddict-item]
            self.assertLessEqual(len(nar.narrate_request(req, nar.ViewNames(view()))["text"]), NARRATION_TEXT_MAX)
        v = view(party=[{"id": "bram", "name": nasty}])
        self.assertLess(len(self.one(hook("retreat"), v)), 200)

    def test_speaker_tag_names_only_a_visible_npc(self) -> None:
        names = nar.ViewNames(view(map={"tokens": [{"id": "npc-1", "name": "Wren"}, {"id": "bram", "name": "Bram"}]}))
        line = nar.narrate_request(nar.build_request(hook("retreat"), "bram"), names)
        self.assertEqual(nar.wrap_line(line, "retreat", names, "npc-1")["speaker"], {"kind": "npc", "id": "npc-1", "name": "Wren"})
        for other in (None, "npc-hid", "bram", ["npc-1"]):
            self.assertEqual(nar.wrap_line(line, "retreat", names, other)["speaker"], {"kind": "narrator"})


class ChronicleTests(unittest.TestCase):
    def test_order_ids_and_nothing_ahead_of_the_view(self) -> None:
        c = nar.ViewerChronicle("bram")
        new = c.add(view(event_id=7), [hook("retreat", 7), hook("encounter_start", 4), hook("object_used", 8)])
        self.assertEqual([w["line"]["event_id"] for w in new], [4, 7])
        ids = [w["line"]["request_id"] for w in c.lines]
        self.assertEqual(len(ids), len(set(ids)))

    def test_party_status_speaks_only_on_change(self) -> None:
        def status(down: bool, mode: str) -> dict[str, Any]:
            h = hook("party_status")
            h["payload"] = {"members": [{"id": "bram", "down": down, "dead": False}], "mode": mode, "room_id": None}
            return h

        c = nar.ViewerChronicle("bram")
        steps = [(False, "exploration"), (False, "combat"), (False, "combat"), (True, "combat"), (True, "combat"), (False, "combat"), (False, "exploration"), (False, "exploration")]
        texts = [[w["line"]["text"] for w in c.add(view(), [status(*s)])] for s in steps]
        self.assertEqual(texts, [[], [], [], ["Bram is down."], [], ["The party is on its feet."], ["The fighting stops."], []])

    def test_secret_goes_only_to_its_viewer_and_reads_once(self) -> None:
        h = hook("secret_revealed", scope="viewer", viewer_ids=["bram"])
        h2 = copy.deepcopy(h)
        h2["payload"]["secret_id"] = "sec-2"
        self.assertEqual(len(nar.ViewerChronicle("bram").add(view(), [h, h2])), 1)
        self.assertEqual(nar.ViewerChronicle("talia").add(view(), [h, h2]), [])
        self.assertEqual(nar.ViewerChronicle("bram").add(view(), [hook("secret_revealed", scope="dm")]), [])
        # A party hook for a secret this viewer doesn't hold (say, after leaving) is not told.
        self.assertEqual(nar.ViewerChronicle("bram").add(view(known_secrets=[]), [hook("secret_revealed")]), [])

    def test_choice_label_is_remembered_and_the_cap_keeps_the_opening(self) -> None:
        c = nar.ViewerChronicle("bram")
        c.add(view(), [hook("scene_enter", 1), hook("choice_prompt", 2)])
        for i in range(3, 3 + nar.MAX_LINES_KEPT + 20):
            c.add(view(event_id=i), [hook("retreat", i)])
        c.add(view(event_id=1000), [hook("resolution", 1000)])
        self.assertEqual(len(c.lines), nar.MAX_LINES_KEPT + 1)
        self.assertEqual(c.lines[0]["line"]["text"], EXPECTED["scene_enter"])
        self.assertEqual(c.lines[-1]["line"]["text"], EXPECTED["resolution"])
        bad_prompt, bad_end = hook("choice_prompt"), hook("resolution")
        bad_prompt["payload"]["choice_id"], bad_end["payload"]["summary_facts"] = None, {}
        self.assertEqual(nar.ViewerChronicle("bram").add(view(), [bad_prompt, bad_end])[-1]["line"]["text"], "The adventure ends.")

    def test_fuzz_malformed_and_hostile_facts(self) -> None:
        rnd = random.Random(238)
        atoms: list[Any] = [None, True, False, -1, 0, 10**30, 1.5, float("nan"), "", "bram", "obj-1", "npc-1", "<script>alert(1)</script>", "\x00\x1b‮", "\ud800", "x" * 9000, "__class__", "{0.__class__}", "%s%n", [], {}]

        def junk(depth: int = 0) -> Any:
            kind = rnd.randrange(6 if depth < 3 else 4)
            if kind < 4:
                return copy.deepcopy(rnd.choice(atoms))
            if kind == 4:
                return [junk(depth + 1) for _ in range(rnd.randrange(4))]
            return {rnd.choice(["id", "name", "label", "result", "down", "dead", "members", "x"]): junk(depth + 1) for _ in range(rnd.randrange(4))}

        produced = 0
        for _ in range(4000):
            name = rnd.choice(HOOK_TYPES)
            h = hook(name)
            target = h["payload"]["result"] if name == "object_used" and rnd.random() < 0.7 else h["payload"]
            for key in rnd.sample(sorted(target), rnd.randrange(len(target) + 1)):
                target[key] = junk()
            for key in ("payload", "event_id", "scope", "hook", "viewer_ids"):
                if rnd.random() < 0.04:
                    h[key] = junk()
            v = view()
            for key in ("party", "map", "known_secrets"):
                if rnd.random() < 0.15:
                    v[key] = junk()
            if rnd.random() < 0.2:
                v["map"] = {k: junk() for k in ("tokens", "objects", "tiles")}
            before = repr((h, v))
            for w in nar.ViewerChronicle("bram").add(v, [h, junk()]):  # type: ignore[list-item]
                produced += 1
                text = w["line"]["text"]
                self.assertTrue(0 < len(text) <= NARRATION_TEXT_MAX)
                self.assertFalse(any(unicodedata.category(c)[0] == "C" or c in "<>" for c in text))
                json.dumps(w).encode("utf-8")
            self.assertEqual(repr((h, v)), before, "inputs are never changed")
        self.assertGreater(produced, 1500)


# ---------------------------------------------------------------------------
# The real engine behind the web game
# ---------------------------------------------------------------------------


def make_game(narrator: str = "offline", seed: int = 7, module: dict[str, Any] | None = None) -> DMGame:
    return DMGame(module or load_fixture(), engine_factory=lambda: ExplorationEngine(RULES), seed=seed, narrator=narrator)


class _TwoSeatScript(webtests._Script):
    """Bram plays the script; the second human seat passes. Every reply is kept per viewer."""

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.replies: list[tuple[str, dict[str, Any]]] = []
        self.texts: list[tuple[str, str]] = []

    def act(self, intent: dict[str, Any], *, ok: bool | None = True) -> dict[str, Any]:
        body = self._send("bram", intent)
        if ok is True:
            self.t.assertTrue(body.get("ok"), body)
        if body.get("ok"):
            self.last = body
            self.hooks.extend(body["hooks"])
        passed = False
        while self.st["mode"] != "ended" and ex.active_actor(self.st) == "talia":
            passed = True
            self.t.assertTrue(self._send("talia", {"type": "end_turn" if self.st["mode"] == "combat" else "wait", "actor_id": "talia"})["ok"])
        if passed:
            v = self._view("bram")
            self.last = {**self.last, "controls": v["controls"], "mode": v["view"]["mode"], "open_choice": v["view"]["open_choice"]}
        return body

    def _send(self, viewer: str, intent: dict[str, Any]) -> dict[str, Any]:
        self.sent.append((viewer, copy.deepcopy(intent)))
        _, body = self.live.intent(intent, viewer=viewer)
        self._keep(viewer, body)
        for other in ("bram", "talia"):
            self._view(other)
        return body

    def _view(self, viewer: str) -> dict[str, Any]:
        status, body = self.live.api("GET", f"/api/dm/view?viewer={viewer}", viewer=viewer)
        self.t.assertEqual(status, 200)
        self._keep(viewer, body)
        return body

    def _keep(self, viewer: str, body: dict[str, Any]) -> None:
        self.replies.append((viewer, body))
        self.texts.append((viewer, json.dumps(body)))
        self.leaks.check_new()  # the shared serialized leak check, per viewer, after every reply
        st = self.st
        vis = VisibilityService.from_state(st["module"], st["visibility"])
        for w in body.get("narration") or []:
            text = w["line"]["text"]
            for o in st["module"]["objects"]:
                if o.get("hidden") or vis.tile_state(viewer, tile_id(o["pos"])) == "hidden":
                    self.t.assertNotIn(o["name"], text)


def play(test: unittest.TestCase, seed: int = 7) -> _TwoSeatScript:
    live = webtests._Live(engine_factory=lambda: ExplorationEngine(RULES))
    live.game.seed = seed
    try:
        s = _TwoSeatScript(test, live, webtests.LeakChecker(test, live))
        status, _ = live.api("POST", "/api/dm/start", {"seats": SEATS})
        test.assertEqual(status, 200)
        for v in ("bram", "talia"):
            s._view(v)
        s.use("door-guard", "open", {"open"})
        s.walk_to({(30, 30)}, max_turns=4)
        s.fight()
        if s.st["mode"] == "exploration":
            s.use("lever-01", "pull", {"down"}, tries=30)
            s.use("vault-door", "bash", {"open", "broken"}, tries=30)
            s.walk_to({(x, y) for x in range(5, 21, 5) for y in range(5, 16, 5)})
            s.use("chest-01", "open", {"empty"}, tries=4)
            oc = s._view("bram")["view"]["open_choice"]
            if oc:
                s.act({"type": "choose", "actor_id": "bram", "choice_id": oc["choice_id"], "option_id": oc["options"][0]["id"]})
        return s
    finally:
        live.close()


def dm_fragments(module: dict[str, Any]) -> set[str]:
    """Every 20-character run of DM-only module text, lower case."""
    out: set[str] = set()
    for t in ex._module_texts(module) + [module["description"].lower()]:
        out |= {t[i : i + 20] for i in range(max(1, len(t) - 19))}
    return out


class CombatOutcomeTests(unittest.TestCase):
    """#249: one line per attack, from one `events_for_viewer` record. Never damage, HP, AC or totals."""

    SEEN = {"bram", "talia", "gob-1", "npc-1"}

    def raw(self, etype: str = "attack_roll", event_id: int = 5, actor: Any = "bram", target: Any = "gob-1", **data: Any) -> dict[str, Any]:
        base = {"target_id": target, "hit": True, "crit": False, "total": 17, "target_ac": 15, "attack_bonus": 5, "rolls": [12]}
        return {"event_id": event_id, "turn": 1, "mode": "combat", "type": etype, "actor_id": actor, "data": {**base, **data}}

    def told(self, *raws: dict[str, Any], event_id: int = 99) -> list[dict[str, Any]]:
        return nar.ViewerChronicle("bram").add(view(event_id=event_id), [], events_for_viewer(list(raws), self.SEEN))

    def test_every_line(self) -> None:
        for raw, text in (
            (self.raw(), "Bram hits Goblin."),
            (self.raw(crit=True), "Bram lands a critical hit on Goblin."),
            (self.raw(hit=False, crit=True), "Bram misses Goblin."),
            (self.raw("spell_attack_roll", actor="gob-1", target="talia"), "Goblin hits Talia."),
            (self.raw(target="gob-hid"), "Bram lands a hit."),
            (self.raw(target="gob-hid", crit=True), "Bram lands a critical hit."),
            (self.raw(target="gob-hid", hit=False), "Bram misses."),
            (self.raw(actor="gob-hid", target="talia"), "An attack hits Talia."),
            (self.raw(actor="gob-hid", target="talia", crit=True), "A critical hit lands on Talia."),
            (self.raw(actor="gob-hid", target="talia", hit=False), "An attack misses Talia."),
        ):
            with self.subTest(text=text):
                (w,) = self.told(raw)
                self.assertEqual((w["beat"], w["speaker"], w["line"]["text"]), ("combat_outcome", {"kind": "narrator"}, text))
                self.assertEqual(set(w["line"]), set(NarrationLine.__annotations__))
                self.assertEqual((w["line"]["event_id"], w["line"]["source"], w["line"]["viewer_ids"]), (5, "offline", ["bram"]))
        self.assertEqual(self.told(self.raw(actor="gob-hid", target="gob-hid-2")), [], "neither side is known: no line")

    def test_request_is_narration_only_with_fixed_facts(self) -> None:
        (ev,) = events_for_viewer([self.raw(crit=True)], self.SEEN)
        req = nar.build_combat_request({**ev, "data": {**ev["data"], "hp_after": 3, "target_ac": 15, "total_damage": 9, "hp_band": "down"}}, "bram")
        assert req is not None
        self.assertEqual(req["facts"], {"type": "attack_roll", "actor_id": "bram", "target_id": "gob-1", "hit": True, "crit": True})
        self.assertEqual(req["hook"], "combat_outcome")
        self.assertLessEqual(set(req), set(NarrationRequest.__annotations__))
        self.assertNotIn("combat_outcome", HOOK_TYPES)
        s = ex.new_session(load_fixture(), [{**x, "seat": "human"} for x in SEATS], 7, RULES)
        self.assertEqual(ex.emit_dm_hook(s, {"hook": "combat_outcome", "scope": "party", "payload": {}})["status"], "invalid_intent")
        fake = {"hook": "combat_outcome", "event_id": 5, "scope": "party", "payload": {"hit": True, "actor_id": "bram"}}
        self.assertEqual(nar.ViewerChronicle("bram").add(view(), [fake]), [], "a hook can't produce one")

    def test_only_finished_attacks_already_received(self) -> None:
        for etype in ("damage_applied", "healing_applied", "combatant_defeated", "condition_applied", "moved", "talked"):
            self.assertEqual(self.told(self.raw(etype)), [], etype)
        self.assertEqual(self.told({**self.raw(), "mode": "exploration"}), [])
        self.assertEqual(self.told(self.raw(event_id=8), event_id=7), [], "never ahead of the view")
        for junk in (None, 5, "x", [], {}, {"mode": "combat", "type": []}, {**self.raw(), "event_id": True}, {**self.raw(), "data": None}, self.raw(hit="yes"), self.raw(hit=1)):
            self.assertIsNone(nar.build_combat_request(junk, "bram"), junk)
        for odd in ([], {}, 7, None, "<b>\u202e"):
            for w in nar.ViewerChronicle("bram").add(view(), [], [self.raw(actor=odd, target=odd), self.raw(target=odd, crit=odd)]):
                self.assertRegex(w["line"]["text"], r"^Bram lands a hit\.$")

    def test_lines_join_hooks_in_event_order(self) -> None:
        c = nar.ViewerChronicle("bram")
        new = c.add(view(event_id=9), [hook("retreat", 7), hook("encounter_start", 4)], events_for_viewer([self.raw(event_id=8), self.raw(event_id=4), self.raw(event_id=5)], self.SEEN))
        self.assertEqual([(w["line"]["event_id"], w["beat"]) for w in new], [(4, "encounter_start"), (4, "combat_outcome"), (5, "combat_outcome"), (7, "retreat"), (8, "combat_outcome")])
        self.assertEqual(len({w["line"]["request_id"] for w in new}), 5)
        self.assertEqual(c.lines, new)

    def test_hidden_numbers_never_change_a_real_fights_lines(self) -> None:
        """Every real attack in four full games: changing each number the engine knows changes
        neither the facts nor the text, and no line holds a digit or a health word."""
        attacks = 0
        for seed in (1, 2, 3, 4):
            state = ex.new_session(load_fixture(), [{**s, "seat": "ai"} for s in SEATS], seed, RULES)
            _, _, results, _ = director.settle(director.new_director(state), state, ExplorationEngine(RULES))
            for r in results:
                for viewer in ("bram", "talia", "aldric"):
                    pv = ex.player_view(r["state"], viewer)
                    seen = {m["id"] for m in pv["party"]} | {t["id"] for t in pv["map"]["tokens"]}
                    changed = copy.deepcopy(r["events"])
                    for e in changed:
                        e["data"].update({k: 987 for k, v in e["data"].items() if isinstance(v, int) and not isinstance(v, bool)})
                        e["data"].update(total=987, target_ac=987, hp_before=987, hp_after=987, total_damage=987)
                    out = []
                    for evs in (r["events"], changed):
                        safe = events_for_viewer(evs, seen)
                        reqs = [q for q in (nar.build_combat_request(e, viewer) for e in safe) if q]
                        out.append((reqs, nar.ViewerChronicle(viewer).add(pv, [], safe)))
                    self.assertEqual(out[0], out[1])
                    for q in out[0][0]:
                        self.assertLessEqual(set(q["facts"]), set(nar.COMBAT_FACTS))
                    for w in out[0][1]:
                        attacks += 1
                        self.assertNotRegex(w["line"]["text"].lower(), r"\d|unhurt|hurt|blood|down|dead|dies|kill|wound|health|damage")
        self.assertGreater(attacks, 30)


def public_names(module: dict[str, Any]) -> set[str]:
    return {x["name"].lower() for key in ("rooms", "objects", "cast") for x in module[key]}


def leaked_strings(entry: Any, module: dict[str, Any], hooks: list[dict[str, Any]] = ()) -> list[str]:  # type: ignore[assignment]
    """Whole DM-only strings found in any string of `entry`: every module DM text, of any
    length and with or without its final punctuation, plus every arc hook's `reason` (as a
    slug or as words). Nothing is masked. The only strings skipped are ones that exactly
    equal a public name, and a `reason` byte-equal to its own hook's `to_stage` when that
    is a declared stage id."""
    stages = {s["id"] for s in module["arc"]["stages"]}
    texts = ex._module_texts(module) + [module["description"].lower()]
    for h in hooks:
        p = h["payload"]
        if h["hook"] == "arc_stage_changed" and not (p["reason"] == p["to_stage"] and p["reason"] in stages):
            texts += [p["reason"].lower(), p["reason"].lower().replace("-", " ").replace("_", " ")]
    wanted = {" ".join(v.split()) for t in texts for v in (t, t.rstrip(" .!?"))} - public_names(module) - {""}
    said = [" ".join(v.lower().split()) for v in ex._strings_in(entry)]
    return sorted(t for t in wanted if any(t in v for v in said))


class WebNarrationTests(unittest.TestCase):
    game_run: _TwoSeatScript

    @classmethod
    def setUpClass(cls) -> None:
        case = cls("test_full_game_reaches_the_choice_and_tells_it")
        cls.game_run = next(r for r in (play(case, seed) for seed in (7, 1, 2, 3, 4, 5, 6, 8, 9, 10)) if (r.st["resolution"] or {}).get("outcome") == "choice")

    def final(self, viewer: str) -> dict[str, Any]:
        return [b for v, b in self.game_run.replies if v == viewer and "view" in b][-1]

    def test_full_game_reaches_the_choice_and_tells_it(self) -> None:
        for viewer in ("bram", "talia"):
            beats = [w["beat"] for w in self.final(viewer)["narration"]]
            for beat in ("scene_enter", "encounter_start", "combat_outcome", "object_used", "secret_revealed", "choice_prompt", "resolution"):
                self.assertIn(beat, beats, viewer)
            texts = [w["line"]["text"] for w in self.final(viewer)["narration"]]
            self.assertIn("The choice is made: Free Wren. The adventure ends.", texts)
            self.assertTrue(texts[0].startswith("The adventure opens: Gatehouse."), "kept after its hook left the view")
            self.assertFalse(any(h["event_id"] == 1 for h in self.final(viewer)["view"]["hooks"]))
            self.assertLess(beats.count("party_status"), 12)

    def check_entry(self, w: dict[str, Any], viewer: str, module: dict[str, Any], hooks: list[dict[str, Any]]) -> None:
        """One serialized narration entry: whole DM strings, 20-character runs, and ids."""
        blob = json.dumps(w, ensure_ascii=False).lower()
        self.assertEqual(leaked_strings(w, module, hooks), [])
        self.assertEqual(w["line"]["viewer_ids"], [viewer])
        self.assertEqual(w["speaker"], {"kind": "narrator"})
        fragments = dm_fragments(module)
        ids = [x["id"] for key in ("cast", "objects", "secrets", "items", "encounters", "resolutions", "choices") for x in module[key]]
        # Public text may share words with DM text ("the iron-bound door"), so mask it first.
        public = [x["name"] for key in ("rooms", "objects", "cast") for x in module[key]]
        public += [t for c in module["choices"] for t in [c["prompt"], *(o["label"] for o in c["options"])]]
        public.sort(key=len, reverse=True)
        for ident in ids:
            if ident != "wren":  # also the public name, in the choice prompt
                self.assertNotIn(ident, blob)
        for name in public:
            blob = blob.replace(name.lower(), "#")
        for i in range(len(blob) - 19):
            self.assertNotIn(blob[i : i + 20], fragments)

    def test_serialized_leaks_per_viewer(self) -> None:
        """Every reply of a full real game. `_keep` also ran the shared LeakChecker on each one."""
        module = self.game_run.live.module
        self.assertGreater(self.game_run.leaks.checked, 60)
        lines = 0
        for viewer, body in self.game_run.replies:
            for w in body.get("narration") or []:
                lines += 1
                self.check_entry(w, viewer, module, self.game_run.st["hooks"])
        self.assertGreater(lines, 100)
        for viewer, text in self.game_run.texts:
            for secret in module["secrets"]:
                self.assertNotIn(secret["text"], text, viewer)

    def test_director_full_game_leaks_per_seat(self) -> None:
        """An all-AI director game (seed 1), so arc hooks go through the gate. The web table
        needs a human seat, so this checks what each seat would be sent after every step."""
        module = load_fixture()
        state = ex.new_session(module, [{**s, "seat": "ai"} for s in SEATS], 1, RULES)
        _, final, results, _ = director.settle(director.new_director(state), state, ExplorationEngine(RULES))
        self.assertEqual(final["mode"], "ended")
        arcs = [h for r in results for h in r["hooks"] if h["hook"] == "arc_stage_changed"]
        self.assertEqual([h["payload"]["to_stage"] for h in arcs], ["complication", "choice", "resolved"])
        live = SimpleNamespace(module=module, game=SimpleNamespace(state=None), bodies=[])
        leaks = webtests.LeakChecker(self, live)  # type: ignore[arg-type]
        books = {s["seat_id"]: nar.ViewerChronicle(s["seat_id"]) for s in SEATS}
        for st, hooks, events in [(state, state["hooks"], []), *((r["state"], r["hooks"], r["events"]) for r in results)]:
            live.game.state = st
            for viewer, book in books.items():
                view, mine = ex.player_view(st, viewer), hooks_for_viewer(hooks, viewer)
                seen = {m["id"] for m in view["party"]} | {t["id"] for t in view["map"]["tokens"]}
                safe = events_for_viewer(events, seen)
                new = book.add(view, mine, safe)
                for w in new:
                    self.check_entry(w, viewer, module, final["hooks"])
                live.bodies.append((viewer, json.dumps({"view": view, "hooks": mine, "events": safe, "narration": new})))
            leaks.check_new()
        self.assertEqual(leaks.checked, len(books) * (len(results) + 1))
        for viewer, book in books.items():
            beats = [w["beat"] for w in book.lines]
            self.assertEqual((beats.count("arc_stage_changed"), beats.count("resolution")), (3, 1), viewer)
            self.assertGreater(beats.count("combat_outcome"), 0, viewer)

    def test_the_leak_gate_catches_leaky_templates(self) -> None:
        """A template that says any whole DM string, however short, or a `reason` must fail the gate."""
        module = load_fixture()
        texts = ex._module_texts(module) + [module["description"]]
        self.assertIn("the lever is up.", texts)  # 16 characters: the 20-character windows can't match it
        view = {"event_id": 5}
        arc = {"hook": "arc_stage_changed", "event_id": 5, "scope": "party", "payload": {"arc_id": "a", "from_stage": "setup", "to_stage": "choice", "reason": "it-was-her"}}

        def told(text: str) -> list[dict[str, Any]]:
            with mock.patch.dict(nar.TEMPLATES, {"arc_stage_changed": lambda f, n, labels: text}):
                return nar.ViewerChronicle("bram").add(view, [arc])

        self.assertEqual(leaked_strings(told("A decision draws near."), module, [arc]), [])
        for t in [*texts, *(t.rstrip(".") for t in texts), "it-was-her", "it was her"]:
            for said in (t, f"Look: {t.upper()} Then on."):
                with self.subTest(said=said):
                    self.assertTrue(leaked_strings(told(said), module, [arc]))
        short = copy.deepcopy(module)
        short["rooms"][0]["story"] = "Run."
        short["rooms"][1]["story"] = "Wren"  # exactly a public name, so it is not a leak
        self.assertEqual(leaked_strings(told("They must run now."), short), ["run"])
        self.assertEqual(leaked_strings(told("Wren waits."), short), [])
        public_reason = {**arc, "payload": {**arc["payload"], "reason": "choice"}}
        self.assertEqual(leaked_strings(told("A choice lies ahead."), module, [public_reason]), [])
        for reason, to_stage in (("choice", "resolved"), ("Choice", "choice"), ("ambush", "ambush")):  # not its stage, not byte-equal, not declared
            odd = {**arc, "payload": {**arc["payload"], "reason": reason, "to_stage": to_stage}}
            self.assertEqual(leaked_strings(told(f"Look: {reason}."), module, [odd]), [reason.lower()])

    def test_order_ids_and_reconnect(self) -> None:
        for viewer in ("bram", "talia"):
            seen: dict[str, str] = {}
            for _, body in [r for r in self.game_run.replies if r[0] == viewer and "narration" in r[1]]:
                last = body["view"]["event_id"] if "view" in body else body["event_id"]
                ids = [w["line"]["event_id"] for w in body["narration"]]
                self.assertEqual(ids, sorted(ids))
                self.assertTrue(all(i <= last for i in ids))
                if "events" in body:
                    self.assertLessEqual(set(ids), {e["event_id"] for e in body["events"]}, "each line's event is in the same reply")
                for w in body["narration"]:  # the same id is always the same line
                    self.assertEqual(seen.setdefault(w["line"]["request_id"], json.dumps(w)), json.dumps(w))
            final = self.final(viewer)["narration"]
            self.assertEqual(len({w["line"]["request_id"] for w in final}), len(final))
            self.assertEqual(len(seen), len(final), "nothing was lost or told twice")

    def _replay(self, narrator: str) -> tuple[str, str, list[Any]]:
        game = make_game(narrator, seed=self.game_run.live.game.seed)
        game.start({"seats": SEATS})
        replies = [game.view(v) for v in ("bram", "talia")]
        for viewer, intent in self.game_run.sent:
            status, body = game.intent({"viewer": viewer, "intent": copy.deepcopy(intent)})
            replies.append((status, body))
        replies += [game.view(v) for v in ("bram", "talia")]
        return ex.session_digest(game.state), json.dumps(ex.build_trace(game.state)), replies

    def test_state_and_trace_identical_off_offline_and_raising(self) -> None:
        def vandal(self: Any, v: dict[str, Any], hooks: list[dict[str, Any]], events: list[dict[str, Any]]) -> None:
            v.clear()
            for h in hooks:
                h["payload"].clear()
            for e in events:
                e["data"].clear()
                e.clear()
            raise RuntimeError("narrator down")

        def strip(replies: list[Any]) -> str:
            return json.dumps([{k: x for k, x in (r[1] if isinstance(r, tuple) else r).items() if k != "narration"} for r in replies])

        offline = self._replay("offline")
        off = self._replay("off")
        with mock.patch.object(nar.ViewerChronicle, "add", vandal), redirect_stderr(io.StringIO()) as err:
            raising = self._replay("offline")
        self.assertIn("RuntimeError", err.getvalue())
        self.assertNotIn("narrator down", err.getvalue())
        self.assertEqual(offline[0], ex.session_digest(self.game_run.st))
        told = [w["beat"] for r in offline[2] for w in (r[1] if isinstance(r, tuple) else r).get("narration") or []]
        self.assertIn("combat_outcome", told, "the runs compared here include attack lines")
        for other in (off, raising):
            self.assertEqual(other[0], offline[0])
            self.assertEqual(other[1], offline[1], "byte-identical trace")
            self.assertEqual(strip(other[2]), strip(offline[2]), "the game replies match too")
            self.assertFalse(any((r[1] if isinstance(r, tuple) else r).get("narration") for r in other[2]))
        self.assertEqual(json.dumps(offline[2]), json.dumps(self._replay("offline")[2]), "same input, same text")

    def test_one_failing_template_keeps_the_game_going(self) -> None:
        game = make_game()
        with mock.patch.dict(nar.TEMPLATES, {"scene_enter": mock.Mock(side_effect=ValueError)}), redirect_stderr(io.StringIO()):
            game.start({"seats": SEATS})
        self.assertEqual(game.view("bram")["narration"], [])
        self.assertEqual(game.intent({"viewer": "bram", "intent": {"type": "wait"}})[0], 200)

    def test_opening_survives_ai_seats_acting_first(self) -> None:
        game = make_game()
        game.start({"seats": [{**SEATS[0], "seat": "ai"}, SEATS[1], {**SEATS[2], "seat": "ai"}]})
        first = game.view("talia")["narration"]
        self.assertEqual(first[0]["line"]["text"], "The adventure opens: Gatehouse.")
        self.assertEqual(first[0]["line"]["event_id"], 1)
        self.assertEqual(first, game.view("talia")["narration"])

    def test_narrator_setting(self) -> None:
        self.assertEqual(make_game().narrator, "offline")
        for bad in ("broker", "gemini:x", "", None):
            with self.assertRaises(ValueError):
                make_game(bad)  # type: ignore[arg-type]
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(dmweb.main_dm(build_parser().parse_args(["--dm-module", "fixture", "--narrator", "broker"])), 2)
        self.assertIn("off, offline", err.getvalue())


class FirstRevealOnlyTests(unittest.TestCase):
    """#234: a choice fallback reveals both secrets, then chest-01 lists them again."""

    def _choice_then_chest(self, shared: bool) -> tuple[dict[str, Any], dict[str, Any], dict[str, nar.ViewerChronicle]]:
        module = load_fixture()
        module["settings"]["shared_memory"] = shared
        party = [{**s, "seat": "human"} for s in SEATS]
        state = ex.new_session(module, party, 7, RULES)
        state["positions"]["bram"] = {"x": 15, "y": 5}  # beside the chest
        state = ex.step_exploration(state, {"type": "wait", "actor_id": "bram"}, RULES)["state"]
        for who in ("talia", "aldric"):
            state = ex.step_exploration(state, {"type": "wait", "actor_id": who}, RULES)["state"]
        ctx = ex._Ctx(state, RULES)
        ctx.update_vis()
        state = ctx.finish()
        books = {v: nar.ViewerChronicle(v) for v in ("bram", "talia")}

        def tell(res: dict[str, Any]) -> dict[str, list[str]]:
            return {v: [w["beat"] for w in b.add(ex.player_view(res["state"], v), hooks_for_viewer(res["hooks"], v))] for v, b in books.items()}

        opened = ex.emit_dm_hook(state, ex.choice_prompt_emit(module, "wren-fate"))
        self.assertEqual(opened["status"], "ok")
        self.assertEqual(sorted(opened["state"]["secrets"]), ["ledger-debt", "wren-confession"])
        first = tell(opened)
        self.assertIn("secret_revealed", first["bram"])
        self.assertEqual("secret_revealed" in first["talia"], shared, "a viewer-scoped secret reaches only its viewer")
        chest = ex.step_exploration(opened["state"], {"type": "interact", "actor_id": "bram", "object": {"object_id": "chest-01", "action": "open"}}, RULES)
        self.assertEqual(chest["status"], "ok", chest["error"])
        return chest, tell(chest), books

    def test_choice_then_chest_lists_and_tells_nothing_again(self) -> None:
        for shared in (True, False):
            with self.subTest(shared_memory=shared):
                chest, beats, books = self._choice_then_chest(shared)
                used = [h for h in chest["hooks"] if h["hook"] == "object_used"]
                self.assertEqual([h["scope"] for h in used], ["party", "dm"])
                for h in used:
                    self.assertEqual(h["payload"]["result"]["secrets_revealed"], [])
                self.assertEqual(used[1]["payload"]["result_dm"]["secrets_revealed"], [])
                event = next(e for e in chest["events"] if e["type"] == "object_result")
                self.assertEqual(event["data"]["result"]["secrets_revealed"], [])
                self.assertFalse([h for h in chest["hooks"] if h["hook"] == "secret_revealed"])
                self.assertEqual(beats["bram"], ["object_used"])
                for book in books.values():
                    self.assertLessEqual([w["beat"] for w in book.lines].count("secret_revealed"), 1)
                    self.assertNotIn("secret", book.lines[-1]["line"]["text"].lower())

    def test_a_first_reveal_is_still_listed(self) -> None:
        for shared in (True, False):
            module = load_fixture()
            module["settings"]["shared_memory"] = shared
            state = ex.new_session(module, [SEATS[0]], 7, RULES)
            state["positions"]["bram"] = {"x": 15, "y": 5}
            ctx = ex._Ctx(state, RULES)
            ctx.update_vis()
            res = ex.step_exploration(ctx.finish(), {"type": "interact", "actor_id": "bram", "object": {"object_id": "chest-01", "action": "open"}}, RULES)
            used = [h for h in res["hooks"] if h["hook"] == "object_used"]
            both = ["ledger-debt", "wren-confession"]
            self.assertEqual(used[1]["payload"]["result_dm"]["secrets_revealed"], both)
            self.assertEqual(used[0]["payload"]["result"]["secrets_revealed"], both if shared else [])


if __name__ == "__main__":
    unittest.main()
