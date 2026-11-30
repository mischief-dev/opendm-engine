"""The model-written epilogue (#257), on the real engine. Every model call goes to a fake transport."""

from __future__ import annotations

import copy
import json
import threading
import unittest
from typing import Any

from srd2024.dm import exploration as ex
from srd2024.dm import llm_narrator as ln
from srd2024.dm import scene as sc
from srd2024.dm.module import load_fixture
from srd2024.dm.web import DMGame, ExplorationEngine
from tests import test_dm_director as td
from tests import test_dm_llm_narrator as tl
from tests import test_dm_web as tw

EPILOGUE = "Quiet settles over the road, and the tale is told."


def epilogue(kind: str, data: dict[str, Any]) -> Any:
    return {"text": EPILOGUE} if kind == "ending" else tl.good(kind, data)


class EndingTests(tl.Base):
    def at_choice(self, fake: Any, *, seats: Any = ("human", "human", "ai"), module: Any = None, **kw: Any) -> DMGame:
        game = self.game(fake, seats=seats, module=module, **kw)
        self.settle(game)
        tl.place(game, "bram", 10, 10)
        game.state = ex.emit_dm_hook(game.state, ex.choice_prompt_emit(game.module, "wren-fate"))["state"]
        # Tell each seat about the prompt, as a normal commit would.
        hooks = [h for h in game.state["hooks"] if h["hook"] == "choice_prompt"]
        with game.lock:
            game._narrate(game.state, [{"hooks": hooks, "events": []}])
            game._seal_jobs()
        game._flush_jobs()
        self.settle(game)
        return game

    def choose(self, game: DMGame, option: str = "free") -> dict[str, Any]:
        status, body = game.intent({"viewer": "bram", "intent": {"type": "choose", "actor_id": "bram", "choice_id": "wren-fate", "option_id": option}})
        self.assertEqual((status, body["mode"]), (200, "ended"))
        return body

    def ending(self, game: DMGame, viewer: str) -> dict[str, Any]:
        (line,) = [w["line"] for w in game.view(viewer)["narration"] if w["beat"] == "resolution"]
        return line

    def sent(self, fake: tl.Fake, kind: str) -> list[dict[str, Any]]:
        return [d for k, d in fake.calls if k == kind]

    def test_every_human_seat_gets_its_own_epilogue_in_place_once(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        fake = tl.Fake(lambda k, d: (release.wait(20) if k == "ending" else None, epilogue(k, d))[1])
        game = self.at_choice(fake)
        body = self.choose(game)
        first = {v: copy.deepcopy(self.ending(game, v)) for v in ("bram", "talia")}
        revs = {v: game.view(v)["narration_rev"] for v in first}
        self.assertIn(first["bram"], [w["line"] for w in body["narration"]])
        others = {v: {k: x for k, x in tl.lines(game, v).items() if k != first[v]["request_id"]} for v in first}
        digest, trace = ex.session_digest(game.state), json.dumps(ex.build_trace(game.state))
        for v, line in first.items():
            self.assertEqual((line["source"], line["rev"], line["text"]), ("offline", 0, "The choice is made: Free Wren. The adventure ends."), v)
        release.set()
        self.settle(game)
        for v, line in first.items():
            self.assertEqual(self.ending(game, v), {**line, "text": EPILOGUE, "source": "llm", "rev": 1})
            self.assertEqual(game.view(v)["narration_rev"], revs[v] + 1)
            self.assertEqual({k: x for k, x in tl.lines(game, v).items() if k != line["request_id"]}, others[v])
        self.assertEqual((len(self.sent(fake, "ending")), len(self.sent(fake, "ending_judge"))), (2, 2), "one of each per human seat, none for the AI seat")
        self.assertEqual((ex.session_digest(game.state), json.dumps(ex.build_trace(game.state))), (digest, trace))
        self.assertEqual(game._replace_ending("bram", {first["bram"]["request_id"]: "again"}), 0)

    def test_payloads_hold_only_what_the_spec_allows(self) -> None:
        for option, res in (("free", "wren-freed"), ("hand-over", "wren-handed-over"), ("leave", "wren-left")):
            fake = tl.Fake(epilogue)
            game = self.at_choice(fake, seats=("human", "ai", "ai"))
            with game.lock:  # Bram knows one secret of the two
                game.state["secrets"]["ledger-debt"]["revealed_to"] = []
            before = [w["line"]["text"] for w in game.view("bram")["narration"]]
            self.choose(game, option)
            self.settle(game)
            module = load_fixture()
            text = {r["id"]: r["text"] for r in module["resolutions"]}
            secret = {s["id"]: s["text"] for s in module["secrets"]}
            (writer,), (judge,) = self.sent(fake, "ending"), self.sent(fake, "ending_judge")
            self.assertEqual(set(writer), {"outcome", "chosen_option", "party_present", "previous_lines", "secrets_known", "context"})
            label = next(o["label"] for o in module["choices"][0]["options"] if o["id"] == option)
            self.assertEqual((writer["outcome"], writer["chosen_option"]), ("choice", label))
            self.assertEqual(writer["secrets_known"], [secret["wren-confession"]])
            self.assertEqual(writer["context"], {"resolution_text": text[res]})
            view = game.view("bram")["view"]
            self.assertEqual(writer["party_present"], sorted(t["name"] for t in view["map"]["tokens"] if t["side"] == "party"))
            self.assertLessEqual(len(writer["previous_lines"]), 6)
            self.assertIn(before[-1], writer["previous_lines"])
            self.assertFalse([t for t in writer["previous_lines"] if "The choice is made" in t], "not its own template")
            self.assertEqual(judge, {
                "forbidden": {"secrets": [secret["ledger-debt"]], "resolutions": [t for r, t in text.items() if r != res]},
                "allowed": writer,
                "candidate": EPILOGUE,
            })
            blob = json.dumps(writer, ensure_ascii=False)
            banned = [secret["ledger-debt"], *(t for r, t in text.items() if r != res), module["hook"], module["description"]]
            banned += [x["story"] for k in ("rooms", "cast", "items") for x in module[k] if x.get("story")]
            banned += [t for o in module["objects"] for t in (o.get("story") or {}).values()]
            for t in [*banned, "ledger-debt", res, "hp_max", tl.FAKE_KEY]:
                self.assertNotIn(t, blob)

    def test_each_seat_gets_only_its_own_secrets_and_lines(self) -> None:
        module = load_fixture()
        module["settings"]["shared_memory"] = False
        fake = tl.Fake(epilogue)
        game = self.at_choice(fake, module=module)
        with game.lock:
            game.state["secrets"]["ledger-debt"]["revealed_to"] = ["bram"]
            game.state["secrets"]["wren-confession"]["revealed_to"] = ["talia"]
            game._chronicles["bram"].lines[-1]["line"]["text"] = "Only Bram was told this."
        self.choose(game)
        self.settle(game)
        secret = {s["id"]: s["text"] for s in module["secrets"]}
        mine = {tuple(d["secrets_known"]): d["previous_lines"] for d in self.sent(fake, "ending")}
        self.assertEqual(set(mine), {(secret["ledger-debt"],), (secret["wren-confession"],)})
        self.assertIn("Only Bram was told this.", mine[(secret["ledger-debt"],)])
        self.assertNotIn("Only Bram was told this.", mine[(secret["wren-confession"],)])
        for d in self.sent(fake, "ending_judge"):
            self.assertFalse(set(d["forbidden"]["secrets"]) & set(d["allowed"]["secrets_known"]))
            self.assertEqual(sorted(d["forbidden"]["secrets"] + d["allowed"]["secrets_known"]), sorted(secret.values()))

    def test_an_option_this_seat_was_not_shown_is_not_sent(self) -> None:
        writer, _ = sc.ending_payloads({"outcome": "<b>"}, {}, load_fixture(), label="", prior=["x"] * 9, context="dm")
        self.assertEqual((writer["outcome"], writer["chosen_option"], len(writer["previous_lines"])), ("other", "", 6))
        self.assertEqual((writer["secrets_known"], writer["context"]), ([], {"resolution_text": ""}))
        fake = tl.Fake(epilogue)
        game = self.game(fake, seats=("human", "ai", "ai"))
        self.settle(game)
        tl.place(game, "bram", 10, 10)
        game.state = ex.emit_dm_hook(game.state, ex.choice_prompt_emit(game.module, "wren-fate"))["state"]
        self.choose(game)  # its Chronicle never got the prompt
        self.settle(game)
        self.assertEqual(self.sent(fake, "ending")[0]["chosen_option"], "")

    def test_public_context_sends_no_module_text_and_has_no_judge(self) -> None:
        fake = tl.Fake(epilogue)
        game = self.at_choice(fake, seats=("human", "ai", "ai"), scene_context="public")
        self.choose(game)
        self.settle(game)
        (writer,) = self.sent(fake, "ending")
        self.assertEqual(set(writer), {"outcome", "chosen_option", "party_present", "previous_lines"})
        self.assertEqual((self.sent(fake, "ending_judge"), self.ending(game, "bram")["source"]), ([], "llm"))
        for t in sc.ModuleStrings(game.module).texts:
            self.assertNotIn(t, sc.norm(json.dumps(writer, ensure_ascii=False)))

    def test_copied_invented_or_unsafe_text_keeps_the_template(self) -> None:
        module = load_fixture()
        chosen = next(r["text"] for r in module["resolutions"] if r["id"] == "wren-freed")
        cases = {
            "guard_leak": [chosen, f"So it ends. {chosen[8:34]}", *(s["text"] for s in module["secrets"]), *(r["text"] for r in module["resolutions"])],
            "guard_outcome": ["Talia lies dead on the road.", "Bram is wounded, but walks on.", "The party was defeated."],
            "guard_number": ["They walked for 3 days."],
            "guard_name": ["The Goblin Oil-Hoarder watches them leave."],
            "guard_length": ["x" * (sc.SCENE_MAX + 1), ""],
            "guard_secret": [f"The end {tl.FAKE_KEY}"],
        }
        for reason, texts in cases.items():
            for text in texts:
                with self.subTest(reason=reason, text=text[:40]):
                    fake = tl.Fake(lambda k, d, t=text: {"text": t} if k == "ending" else tl.good(k, d))
                    game = self.at_choice(fake, seats=("human", "ai", "ai"))
                    self.choose(game)
                    self.settle(game)
                    line = self.ending(game, "bram")
                    self.assertEqual((line["source"], line["rev"]), ("offline", 0))
                    self.assertEqual(game.live.stats["fallback_lines"][reason], 1)
                    self.assertEqual(self.sent(fake, "ending_judge"), [], "the guards run before the judge")

    def test_disguised_dm_text_keeps_the_template(self) -> None:
        """The #254 r1 fix covers epilogues too, even for a secret and an ending this seat may hear about."""
        module = load_fixture()
        chosen = next(r["text"] for r in module["resolutions"] if r["id"] == "wren-freed")
        secret = next(x["text"] for x in module["secrets"] if x["id"] == "wren-confession")
        for source in (secret, chosen):
            for how, said in tl.disguises(source).items():
                with self.subTest(how=how, source=source[:12]):
                    fake = tl.Fake(lambda k, d, t=said: {"text": t} if k == "ending" else tl.good(k, d))
                    game = self.at_choice(fake, seats=("human", "ai", "ai"))
                    self.choose(game)
                    self.settle(game)
                    self.assertEqual((self.ending(game, "bram")["source"], self.ending(game, "bram")["rev"]), ("offline", 0))
                    self.assertEqual((len(self.sent(fake, "ending")), self.sent(fake, "ending_judge")), (1, []))

    def test_the_judge_fails_closed(self) -> None:
        for verdict in ({"reveals": True}, {"reveals": "false"}, {"reveals": False, "x": 1}, [], "no", "", TimeoutError(), RuntimeError("LLM HTTP 500")):
            with self.subTest(verdict=str(verdict)):
                fake = tl.Fake(lambda k, d, v=verdict: tl.only("ending_judge", v)(k, d) if k == "ending_judge" else epilogue(k, d))
                game = self.at_choice(fake, seats=("human", "ai", "ai"))
                self.choose(game)
                self.settle(game)
                self.assertEqual((self.ending(game, "bram")["source"], self.ending(game, "bram")["rev"]), ("offline", 0))
                self.assertEqual(game.live.stats["lines"]["ending"], 0)
                self.assertGreater(len(self.sent(fake, "ending_judge")), 0)

    def test_after_the_end_only_the_resolution_line_can_change(self) -> None:
        release, started = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        hold = {"on": False}

        def reply(kind: str, data: dict[str, Any]) -> Any:
            if hold["on"] and kind == "rewrite":
                started.set()
                release.wait(20)
            return epilogue(kind, data)

        fake = tl.Fake(reply)
        game = self.at_choice(fake, seats=("human", "ai", "ai"))
        hold["on"] = True
        old = self.job("bram", n=2, apply=game._replace_lines)
        self.assertTrue(game.live.enqueue(old))
        self.assertTrue(started.wait(10))
        for i in range(ln.QUEUE_MAX):  # a full queue can't crowd out the epilogue
            self.assertTrue(game.live.enqueue(self.job("bram", n=3, apply=game._replace_lines, prefix=f"q{i}-")))
        before = {k: x for k, x in tl.lines(game, "bram").items()}
        self.choose(game)
        rid = self.ending(game, "bram")["request_id"]
        target = next(iter(before))
        self.assertEqual(game._replace_lines("bram", {rid: "late", target: "late"}), 0)
        for texts in ({target: "late"}, {rid: "late", target: "late"}, {}, {"made-up": "late"}):
            self.assertEqual(game._replace_ending("bram", texts), 0, texts)
        self.assertEqual(game._replace_ending("talia", {rid: "late"}), 0, "an AI seat has no Chronicle")
        calls = len(fake.calls)
        release.set()
        self.settle(game)
        self.assertEqual(fake.kinds()[calls:], ["ending", "ending_judge"], "the waiting jobs were never sent")
        self.assertEqual(self.ending(game, "bram")["text"], EPILOGUE)
        self.assertEqual({k: x for k, x in tl.lines(game, "bram").items() if k in before}, before)
        self.assertEqual(game.live.stats["fallback_lines"]["overflow"], 0)
        self.assertEqual(game.live.stats["fallback_lines"]["late"], 2 + 3 * ln.QUEUE_MAX)

    def test_closed_reset_or_tripped_sessions_drop_it(self) -> None:
        for how in ("close", "reset", "trip"):
            release, started = threading.Event(), threading.Event()
            self.addCleanup(release.set)

            def reply(kind: str, data: dict[str, Any], r: Any = release, s: Any = started) -> Any:
                if kind == "ending":
                    s.set()
                    r.wait(20)
                return epilogue(kind, data)

            game = self.at_choice(tl.Fake(reply), seats=("human", "ai", "ai"))
            self.choose(game)
            self.assertTrue(started.wait(10))
            saved = game.state
            if how == "close":
                game.close()
            elif how == "trip":
                game.live._result("quota")
            else:
                with game.lock:
                    game.state = None
            release.set()
            self.settle(game)
            game.state = saved
            self.assertEqual(self.ending(game, "bram")["rev"], 0, how)

    def test_retreat_and_defeat_get_one_and_a_dm_layer_ending_does_not(self) -> None:
        for outcome, res in (("retreat", "retreated"), ("defeat", "party-fell")):
            fake = tl.Fake(epilogue)
            game = self.game(fake, seats=("human", "ai", "ai"))
            self.settle(game)
            ctx = ex._Ctx(copy.deepcopy(game.state), tl.RULES)
            ex._end_session(ctx, res, outcome, {})
            with game.lock:
                hooks, game.state = ctx.hooks, ctx.finish()
                game._narrate(game.state, [{"hooks": hooks, "events": []}])
                game._seal_jobs()
            game._flush_jobs()
            self.settle(game)
            (writer,) = self.sent(fake, "ending")
            text = next(r["text"] for r in game.module["resolutions"] if r["id"] == res)
            self.assertEqual((writer["outcome"], writer["chosen_option"], writer["context"]["resolution_text"]), (outcome, "", text))
            self.assertEqual(self.ending(game, "bram")["source"], "llm")
        fake = tl.Fake(epilogue)
        game = self.game(fake)
        self.settle(game)
        game.decision(td.decide_body("bram"))  # give up: no resolution hook
        self.settle(game)
        self.assertEqual(self.sent(fake, "ending"), [])

    def test_off_offline_and_llm_end_the_same_way(self) -> None:
        def run(narrator: str, reply: Any = None) -> tuple[str, str, str]:
            module = load_fixture()
            live = self.live(tl.Fake(reply), module) if narrator == "llm" else None
            game = DMGame(module, engine_factory=lambda: ExplorationEngine(tl.RULES), seed=7, dm_stub=False, narrator=narrator, live=live)
            replies: list[Any] = [game.start({"seats": tl.seat_list(("human", "human", "ai"))})]
            tl.place(game, "bram", 10, 10)
            game.state = ex.emit_dm_hook(game.state, ex.choice_prompt_emit(module, "wren-fate"))["state"]
            replies.append(self.choose(game))
            if live:
                self.settle(game)
            replies.append({v: {k: x for k, x in game.view(v).items() if k != "narration_rev"} for v in ("bram", "talia")})
            strip = json.dumps(replies, default=str)
            data = json.loads(strip)
            for r in (data[1], *data[2].values()):
                r.pop("narration")
            return ex.session_digest(game.state), json.dumps(ex.build_trace(game.state)), json.dumps(data)

        want = run("offline")
        self.assertEqual(run("off"), want)
        for reply in (epilogue, lambda k, d: "garbage", tl.raiser(TimeoutError()), tl.raiser(RuntimeError("LLM HTTP 429")), tl.raiser(ValueError("boom"))):
            self.assertEqual(run("llm", reply), want)

    def test_nothing_leaks_over_http(self) -> None:
        module = load_fixture()
        live = tw._Live(module, engine_factory=lambda: ExplorationEngine(tl.RULES))
        self.addCleanup(live.close)
        fake = tl.Fake(epilogue)
        live.game.narrator, live.game.live, live.game.dm_stub = "llm", self.live(fake, module), False
        self.assertEqual(live.api("POST", "/api/dm/start", {"seats": tl.seat_list(("human", "human", "ai"))})[0], 200)
        leaks = tw.LeakChecker(self, live)
        tl.place(live.game, "bram", 10, 10)
        live.game.state = ex.emit_dm_hook(live.game.state, ex.choice_prompt_emit(live.game.module, "wren-fate"))["state"]
        status, _ = live.intent({"type": "choose", "actor_id": "bram", "choice_id": "wren-fate", "option_id": "free"})
        self.assertEqual(status, 200)
        self.settle(live.game)
        for viewer in ("bram", "talia"):
            _, body = live.api("GET", f"/api/dm/view?viewer={viewer}", viewer=viewer)
            self.assertIn(EPILOGUE, json.dumps(body))
        leaks.check_new()
        self.assertGreater(leaks.checked, 2)

    def test_prompts_are_fixed_and_data_is_json_only(self) -> None:
        fake = tl.Fake(epilogue)
        game = self.at_choice(fake, seats=("human", "ai", "ai"))
        self.choose(game)
        self.settle(game)
        systems = [p["system_instruction"]["parts"][0]["text"] for _, _, p, _ in fake.raw[-2:]]
        self.assertEqual(systems, [sc.ENDING_SYSTEM, sc.ENDING_JUDGE_SYSTEM])
        for _, _, payload, _ in fake.raw[-2:]:
            self.assertIsInstance(json.loads(payload["contents"][0]["parts"][0]["text"]), dict)


if __name__ == "__main__":
    unittest.main()
