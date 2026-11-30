"""The DM director (`srd2024.dm.director`, #237), on the real engine.

Crisis states are real sessions with HP, alive flags or death saves set directly, so each
trigger is deterministic. Replay and digest tests only use untouched, fully recorded runs.
"""

from __future__ import annotations

import copy
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from typing import Any
from unittest import mock

from srd2024.arena import web_server
from srd2024.dm import director as d
from srd2024.dm import exploration as x
from srd2024.dm.module import load_fixture, validate_module
from srd2024.dm.web import DMGame, ExplorationEngine
from tests import test_dm_web as tw

MOD = load_fixture()
IDS = ("bram", "talia", "aldric")


def engine() -> ExplorationEngine:
    return ExplorationEngine(tw.rules())


def session(*seats: str, seed: int = 7, module: dict[str, Any] | None = None) -> dict[str, Any]:
    party = [{"seat_id": p, "prefab_id": p, "seat": s} for p, s in zip(IDS, seats)]
    return engine().new_session(copy.deepcopy(module or MOD), party, seed)


def settle(state: dict[str, Any], dm: dict[str, Any] | None = None) -> tuple[Any, ...]:
    return d.settle(dm or d.new_director(state), state, engine())


def set_hp(state: dict[str, Any], pid: str, hp: int, *, alive: bool = True, successes: int = 0) -> None:
    rec = d._rec(state, pid)
    rec.update(hp=hp, alive=alive)
    rec["death_saves"] = {"successes": successes, "failures": 0 if alive else 3}


def in_combat(*seats: str) -> dict[str, Any]:
    """A real session in the guardroom fight, at whichever combatant won initiative."""
    st = session(*seats)
    ctx = x._Ctx(copy.deepcopy(st), tw.rules())
    x._start_combat(ctx, ctx.module["encounters"][0], "manual")
    return ctx.finish()


def live_director(seats: list[dict[str, str]] | None = None, module: dict[str, Any] | None = None) -> tw._Live:
    live = tw._Live(module)
    live.game.dm_stub = False
    status, body = live.api("POST", "/api/dm/start", {"seats": seats or tw.SEATS})
    assert status == 200, body
    return live


def decide_body(viewer: Any = "bram", decision_id: Any = None, option: Any = "give_up") -> dict[str, Any]:
    return {"viewer": viewer, "decision_id": decision_id, "option": option}


class StubParityTests(unittest.TestCase):
    def test_stub_is_default_and_unchanged(self) -> None:
        live = tw._Live()
        self.addCleanup(live.close)
        self.assertTrue(live.game.dm_stub)
        live.start()
        self.assertIsNone(live.game.director)
        with mock.patch.object(d, "settle", side_effect=AssertionError("director ran with the stub on")):
            _, view = live.api("GET", "/api/dm/view?viewer=bram", viewer="bram")
            _, reply = live.intent({"type": "wait", "actor_id": "bram"})
        self.assertEqual(set(view), {"view", "told_event_id", "controls", "viewers", "narration", "narration_rev"})
        self.assertIsNone(view["narration_rev"])  # a number only with --narrator llm (#253)
        self.assertEqual(
            set(reply),
            {"ok", "error", "event_id", "told_event_id", "mode", "room_id", "deltas", "hooks", "events", "narration", "party", "open_choice", "active_actor_id", "controls", "ai_steps", "ai_stopped"},
        )
        for method in ("GET", "POST"):
            self.assertEqual(live.api(method, "/api/dm/decision", decide_body())[0], 404)

    def test_stub_choice_still_opens_on_entry(self) -> None:
        st = session("human")
        st["positions"]["bram"] = {"x": 10, "y": 10}
        game = DMGame(MOD, engine_factory=engine)
        out, results, _ = game._settle(st)
        self.assertEqual(out["open_choice"], "wren-fate")
        self.assertEqual([h["hook"] for r in results for h in r["hooks"]][0], "choice_prompt")


class ReplyRoomTests(unittest.TestCase):
    """Every reply carries the viewer's own `PlayerView.room_id`, so its room label can't lag (#233)."""

    def test_room_follows_each_seat_and_clears_on_leaving(self) -> None:
        module = copy.deepcopy(MOD)
        next(o for o in module["objects"] if o["id"] == "door-guard")["start_state"] = "open"
        module["encounters"][0]["trigger"] = {"type": "manual"}
        module["start"]["positions"] = [{"x": 20, "y": 30}, {"x": 10, "y": 35}, {"x": 15, "y": 35}]
        seats = [{"seat_id": p, "prefab_id": p, "seat": "human"} for p in ("bram", "talia")]
        for director in (False, True):
            with self.subTest(director=director):
                live = live_director(seats, module) if director else tw._Live(module)
                self.addCleanup(live.close)
                if not director:
                    self.assertEqual(live.api("POST", "/api/dm/start", {"seats": seats})[0], 200)
                leaks = tw.LeakChecker(self, live)

                def act(viewer: str, intent: dict[str, Any]) -> Any:
                    status, body = live.intent({"actor_id": viewer, **intent}, viewer)
                    self.assertEqual(status, 200, body)
                    _, view = live.api("GET", f"/api/dm/view?viewer={viewer}", viewer=viewer)
                    self.assertEqual(body["room_id"], view["view"]["room_id"])
                    leaks.check_new()
                    return body["room_id"]

                self.assertEqual(act("bram", {"type": "move", "to": {"x": 30, "y": 30}}), "guardroom")
                self.assertEqual(act("talia", {"type": "wait"}), "gatehouse", "her own room, not Bram's")
                self.assertEqual(act("bram", {"type": "wait"}), "guardroom")
                self.assertIsNone(act("talia", {"type": "retreat", "exit_id": "stair-up"}))


class ToldEventTests(unittest.TestCase):
    """The Viewer panel's event number never moves for something that seat can't see (#256 r1, MF1)."""

    ARC = {"hook": "arc_stage_changed", "scope": "dm", "payload": {"arc_id": "lamplighter-arc", "from_stage": "setup", "to_stage": "complication", "reason": "complication"}}

    def game(self, module: dict[str, Any] | None = None, director: bool = True) -> DMGame:
        game = DMGame(module or MOD, engine_factory=engine, dm_stub=not director)
        game.start({"seats": [{"seat_id": p, "prefab_id": p, "seat": "human"} for p in ("bram", "talia")]})
        return game

    def act(self, game: DMGame, who: str, **intent: Any) -> dict[str, Any]:
        status, body = game.intent({"viewer": who, "intent": {"actor_id": who, **intent}})
        self.assertEqual(status, 200, body)
        return body

    def dm_only(self, game: DMGame) -> dict[str, Any]:
        res = x.emit_dm_hook(game.state, copy.deepcopy(self.ARC))
        self.assertEqual(res["status"], "ok", res.get("dm_error"))
        game.state = res["state"]
        return res

    def test_a_another_seats_unseen_step_does_not_move_it(self) -> None:
        for director in (False, True):
            game = self.game(director=director)
            self.assertEqual({v: game.view(v)["told_event_id"] for v in ("bram", "talia")}, {"bram": 1, "talia": 1}, "the opening")
            self.assertEqual(self.act(game, "bram", type="move", to={"x": 15, "y": 30})["told_event_id"], 2)
            self.assertEqual(self.act(game, "talia", type="wait")["told_event_id"], 3, "her own step")
            view = game.view("bram")
            self.assertEqual((view["told_event_id"], view["view"]["event_id"]), (2, 3))

    def test_b_a_dm_only_hook_does_not_move_it(self) -> None:
        game = self.game()
        self.assertEqual(self.act(game, "bram", type="wait")["told_event_id"], 2)
        res = self.dm_only(game)
        self.assertEqual((game.view("bram")["told_event_id"], game.view("bram")["view"]["event_id"]), (2, 3))
        # Also when it is part of the seat's own commit: the reply has a bare `dm_hook` event for it.
        reply = game._reply("bram", [res], {})
        self.assertEqual([(e["event_id"], e["type"]) for e in reply["events"]], [(3, "dm_hook")])
        self.assertEqual((reply["told_event_id"], reply["hooks"]), (2, []))
        # A party hook is told to every seat.
        party = x.emit_dm_hook(game.state, {**copy.deepcopy(self.ARC), "scope": "party"})
        game.state = party["state"]
        self.assertEqual(game._reply("bram", [party], {})["told_event_id"], 4)
        self.assertEqual(game.view("talia")["told_event_id"], 4)

    def test_c_a_decision_reply_with_no_events_does_not_move_it(self) -> None:
        game = self.game()
        self.act(game, "bram", type="wait")
        reply = game.decision(decide_body("talia"))
        self.assertEqual((reply["events"], reply["hooks"], reply["event_id"], reply["told_event_id"]), ([], [], 2, 1))

    def test_the_map_snapshots_event_id_is_not_used(self) -> None:
        """That id is shared: it moves whenever anyone's map could have changed."""
        module = copy.deepcopy(MOD)
        module["settings"]["shared_memory"] = False
        game = self.game(module)
        before = game.view("bram")
        ctx = x._Ctx(copy.deepcopy(game.state), tw.rules())  # a goblin moves behind the closed door
        ctx.event("moved", "goblin-a", {"to": {"x": 45, "y": 30}}, mode="combat")
        ctx.st["cast"]["goblin-a"]["pos"] = {"x": 45, "y": 30}
        ctx.update_vis()
        game.state = ctx.finish()
        hidden = {"events": ctx.events, "hooks": ctx.hooks, "deltas": ctx.deltas}
        self.assertNotIn("bram", ctx.deltas)
        after = game.view("bram")
        self.assertGreater(after["view"]["map"]["event_id"], before["view"]["map"]["event_id"])
        self.assertEqual(after["told_event_id"], before["told_event_id"])
        reply = game._reply("bram", [hidden], {})
        self.assertEqual([e["actor_id"] for e in reply["events"]], [None], "an unseen actor is blanked")
        self.assertEqual(reply["told_event_id"], before["told_event_id"])

    def test_seen_changes_reach_the_other_seat_and_it_never_goes_back(self) -> None:
        module = copy.deepcopy(MOD)
        next(o for o in module["objects"] if o["id"] == "door-guard")["start_state"] = "open"
        module["encounters"][0]["trigger"] = {"type": "manual"}
        module["start"]["positions"] = [{"x": 20, "y": 30}, {"x": 10, "y": 35}, {"x": 15, "y": 35}]
        game = self.game(module)
        told = {v: [game.view(v)["told_event_id"]] for v in ("bram", "talia")}
        for who, intent in (("bram", {"type": "move", "to": {"x": 30, "y": 30}}), ("talia", {"type": "wait"}), ("bram", {"type": "wait"}), ("talia", {"type": "move", "to": {"x": 15, "y": 30}})):
            body = self.act(game, who, **intent)
            told[who].append(body["told_event_id"])
            for v in told:
                told[v].append(game.view(v)["told_event_id"])
        for v, ids in told.items():
            self.assertEqual(ids, sorted(ids), v)
        party = [(h["event_id"], h["hook"]) for h in game.state["hooks"] if h["event_id"] > 1]
        self.assertEqual(party, [(2, "scene_enter"), (3, "arc_stage_changed")])
        self.assertEqual(told["talia"][1], 3, "the party-wide stage hook")
        # Talia's last move has no hook. Her own reply counts it, and so would any delta it gave Bram.
        self.assertEqual((told["talia"][-1], game.state["event_id"]), (6, 6))

    def test_a_seat_that_sees_a_move_is_told_through_its_own_map_delta(self) -> None:
        game = self.game()
        body = self.act(game, "bram", type="move", to={"x": 15, "y": 30})  # in Talia's sight, with no hook
        self.assertEqual((body["hooks"], body["told_event_id"]), ([], 2))
        self.assertEqual(game.view("talia")["told_event_id"], 2)

    def test_a_seats_own_map_delta_counts_and_another_seats_does_not(self) -> None:
        game = self.game()
        game._tell_deltas([{"deltas": {"talia": {"event_id": 40}}}])
        self.assertEqual({v: game.view(v)["told_event_id"] for v in ("bram", "talia")}, {"bram": 1, "talia": 40})
        game._tell_deltas([{"deltas": {"talia": {"event_id": 7}, "nobody": {"event_id": 90}}}, {}])
        self.assertEqual(game.view("talia")["told_event_id"], 40, "never goes back")

    def test_the_game_itself_is_unchanged(self) -> None:
        game = self.game()
        self.act(game, "bram", type="wait")
        before = json.dumps(game.state, sort_keys=True)
        for _ in range(3):
            game.view("bram"), game.view("talia"), game.table()
        self.assertEqual(json.dumps(game.state, sort_keys=True), before)
        self.assertNotIn("told", before)


class DirectorFlagTests(unittest.TestCase):
    """`bin/srd-web --dm-module ... --director` (#246). The stub stays the default."""

    def run_cli(self, *flags: str) -> tuple[int, Any, str]:
        """Run the real CLI entry point up to the point where it would serve."""
        made: list[DMGame] = []

        class Server:
            url = "http://127.0.0.1:0/"

            def __init__(self, game: DMGame, *, port: int) -> None:
                made.append(game)

            def serve_forever(self, poll_interval: float) -> None:
                raise KeyboardInterrupt

            def server_close(self) -> None:
                pass

        err = io.StringIO()
        with mock.patch("srd2024.dm.web.DMServer", Server), redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = web_server.main(list(flags))
        return code, made[0] if made else None, err.getvalue()

    def test_flag_selects_the_director_and_the_default_is_the_stub(self) -> None:
        for flags, stub, layer in (((), True, "stub"), (("--director",), False, "director")):
            with self.subTest(flags=flags):
                code, game, err = self.run_cli("--dm-module", "fixture", *flags)
                self.assertEqual((code, game.dm_stub, game.narrator), (0, stub, "offline"))
                self.assertIn(f"DM layer: {layer}.", err)
                game.start({"seats": tw.SEATS})
                self.assertEqual(game.director is None, stub)
                self.assertEqual("director" in game.view("bram"), not stub)

    def test_director_combines_with_narrator_and_needs_a_module(self) -> None:
        code, game, _ = self.run_cli("--dm-module", "fixture", "--director", "--narrator", "off")
        self.assertEqual((code, game.dm_stub, game.narrator), (0, False, "off"))
        code, game, err = self.run_cli("--director")
        self.assertEqual((code, game), (2, None))
        self.assertIn("--director needs --dm-module", err)


class RunTests(unittest.TestCase):
    def check_arc(self, dm: dict[str, Any], results: list[dict[str, Any]], module: dict[str, Any]) -> list[str]:
        declared = [s["id"] for s in module["arc"]["stages"]]
        arcs = [h["payload"] for r in results for h in r["hooks"] if h["hook"] == "arc_stage_changed"]
        seen = [module["arc"]["start_stage"]] + [a["to_stage"] for a in arcs]
        self.assertEqual(seen, dm["stages_seen"])
        self.assertEqual(len(seen), len(set(seen)), "no stage repeats")
        self.assertEqual([a["from_stage"] for a in arcs], seen[:-1])
        for a in arcs:
            self.assertEqual(a["reason"], a["to_stage"])
            self.assertIn(a["reason"], declared)
        return seen

    def test_all_ai_runs_end_replay_and_keep_arc_order(self) -> None:
        outcomes = set()
        for seed, n in ((1, 1), (2, 1), (4, 2), (5, 2), (7, 3)):
            with self.subTest(seed=seed, party=n):
                st = session(*["ai"] * n, seed=seed)
                before = x.session_digest(st)
                dm, end, results, info = settle(st)
                self.assertEqual(x.session_digest(st), before, "settle never mutates its input")
                self.assertEqual(info["stopped"], "ended")
                self.assertEqual(end["mode"], "ended")
                outcomes.add(dm["outcome"]["outcome"])
                seen = self.check_arc(dm, results, MOD)
                if dm["outcome"]["outcome"] == "resolved":
                    self.assertEqual(seen, list(d.STAGES))
                else:
                    self.assertNotIn("resolved", seen)
                replay = x.replay_exploration(x.build_trace(end), MOD, tw.rules())
                self.assertTrue(replay["deterministic_match"], replay)
                again = settle(st)
                self.assertEqual(json.dumps([dm, end], sort_keys=True), json.dumps(again[:2], sort_keys=True))
                self.assertNotIn("director", end)
        self.assertEqual(outcomes, {"resolved", "wiped"})

    def test_human_fixture_run_over_http(self) -> None:
        live = live_director()
        self.addCleanup(live.close)
        leaks = tw.LeakChecker(self, live)
        leaks.check_new()
        s = tw._Script(self, live, leaks)
        real_act = s.act

        def act(intent: dict[str, Any], *, ok: bool | None = True) -> dict[str, Any]:
            dec = (live.game.director or {}).get("decision")
            if dec:  # a crisis: play on
                status, body = live.api("POST", "/api/dm/decision", decide_body("bram", dec["id"], "continue"), viewer="bram")
                self.assertEqual(status, 200, body)
                leaks.check_new()
                s.hooks.extend(body["hooks"])
                return body
            return real_act(intent, ok=ok)

        s.act = act  # type: ignore[method-assign]
        self.assertTrue(s.use("door-guard", "open", {"open"}))
        s.walk_to({(30, 30)}, max_turns=3)
        s.fight()
        self.assertEqual(s.st["mode"], "exploration")
        self.assertTrue(s.use("lever-01", "pull", {"down"}, tries=30))
        self.assertTrue(s.use("vault-door", "bash", {"open", "broken"}, tries=30))
        for _ in range(60):
            if s.st["open_choice"]:
                break
            s.walk_to({(x_, y) for x_ in range(5, 21, 5) for y in range(5, 16, 5)}, max_turns=1)
            if not s.st["open_choice"]:
                s.act({"type": "wait", "actor_id": "bram"})
        oc = s.last["open_choice"]
        self.assertEqual(oc["for_actor_ids"], ["bram"], "the human seat makes the choice")
        s.act({"type": "choose", "actor_id": "bram", "choice_id": oc["choice_id"], "option_id": "free"})
        outcome = s.last["director"]["outcome"]
        self.assertEqual((outcome["outcome"], outcome["arc_stage"], outcome["resolution_id"]), ("resolved", "resolved", "wren-freed"))
        self.assertEqual(set(outcome["secrets_revealed"]), {"ledger-debt", "wren-confession"})
        arcs = [h["payload"]["to_stage"] for h in s.hooks if h["hook"] == "arc_stage_changed"]
        self.assertEqual(arcs, ["complication", "choice", "resolved"])
        live.api("GET", "/api/dm/view?viewer=bram", viewer="bram")
        leaks.check_new()
        self.assertGreater(leaks.checked, 10)
        replay = x.replay_exploration(x.build_trace(s.st), live.module, tw.rules())
        self.assertTrue(replay["deterministic_match"], replay)

    def test_modules_with_other_stages(self) -> None:
        for ids, want in ((["prologue", "finale"], ["prologue"]), (["prologue", "resolved"], ["prologue", "resolved"]), (["choice", "complication"], ["choice"])):
            with self.subTest(stages=ids):
                mod = copy.deepcopy(MOD)
                mod["arc"]["stages"] = [{"id": i, "name": i.title()} for i in ids]
                mod["arc"]["start_stage"] = ids[0]
                self.assertEqual(validate_module(mod), [])
                dm, _, results, _ = settle(session("ai", "ai", "ai", module=mod))
                self.assertEqual(dm["outcome"]["outcome"], "resolved")
                self.assertEqual(self.check_arc(dm, results, mod), want)

    def test_refused_emits_are_not_retried(self) -> None:
        """The run still finishes when the engine refuses every arc hook (here the arc id is
        DM text), and no refused stage is sent again. Likewise for a refused choice."""
        mod = copy.deepcopy(MOD)
        mod["hook"] = f"They call it the {mod['arc']['id']}."
        sent: list[str] = []

        class Spy(ExplorationEngine):
            def emit_dm_hook(self, state: dict[str, Any], emit: dict[str, Any]) -> dict[str, Any]:
                if emit["hook"] == "arc_stage_changed":
                    sent.append(emit["payload"]["to_stage"])
                return super().emit_dm_hook(state, emit)

        st = session("ai", "ai", "ai", module=mod)
        dm, _, results, _ = d.settle(d.new_director(st), st, Spy(tw.rules()))
        self.assertEqual(dm["outcome"]["outcome"], "resolved")
        self.assertEqual(dm["stages_seen"], list(d.STAGES))
        self.assertEqual(sent, ["complication", "choice", "resolved"])
        self.assertFalse([h for r in results for h in r["hooks"] if h["hook"] == "arc_stage_changed"])

        class NoChoice(ExplorationEngine):
            def emit_dm_hook(self, state: dict[str, Any], emit: dict[str, Any]) -> dict[str, Any]:
                if emit["hook"] == "choice_prompt":
                    return {"status": "invalid_intent", "state": state}
                return super().emit_dm_hook(state, emit)

        st = session("ai", "ai", "ai")
        dm, end, _, info = d.settle(d.new_director(st), st, NoChoice(tw.rules()))
        self.assertEqual(info["stopped"], "ended")
        self.assertIn(dm["outcome"]["outcome"], ("retreated", "gave_up"))
        self.assertTrue(x.replay_exploration(x.build_trace(end), MOD, tw.rules())["deterministic_match"])


class EmitTests(unittest.TestCase):
    """What the director asks the engine to emit (#245)."""

    def test_stage_words_in_dm_text_do_not_block_the_arc(self) -> None:
        mod = copy.deepcopy(MOD)
        mod["hook"] = "Expect one complication after another."
        st = session("ai", "ai", "ai", module=mod)
        dm, end, results, _ = settle(st)
        self.assertEqual(dm["outcome"]["outcome"], "resolved")
        arcs = [h["payload"] for r in results for h in r["hooks"] if h["hook"] == "arc_stage_changed"]
        self.assertEqual([(a["from_stage"], a["to_stage"]) for a in arcs], list(zip(d.STAGES, d.STAGES[1:])))
        self.assertTrue(x.replay_exploration(x.build_trace(end), mod, tw.rules())["deterministic_match"])

    def test_every_choice_prompt_is_party_scope_with_no_viewer_ids(self) -> None:
        prompts: list[dict[str, Any]] = []

        class Spy(ExplorationEngine):
            def emit_dm_hook(self, state: dict[str, Any], emit: dict[str, Any]) -> dict[str, Any]:
                if emit["hook"] == "choice_prompt":
                    prompts.append(copy.deepcopy(emit))
                return super().emit_dm_hook(state, emit)

        spy = Spy(tw.rules())
        st = session("ai", "ai", "ai")  # room wait, sent to anyone
        d.settle(d.new_director(st), st, spy)
        self.assertEqual([p["payload"]["for_actor_ids"] for p in prompts], [[]])
        st = session("human", "ai")  # sent to the human seat, then to anyone once that human is down
        st["positions"].update(bram={"x": 10, "y": 10}, talia={"x": 15, "y": 10})
        st["turn"] = 100
        dm = d.new_director(st)
        dm["room_since"]["wren-fate"] = 0
        dm, st, _, _ = d.settle(dm, st, spy)
        self.assertEqual(prompts[-1]["payload"]["for_actor_ids"], ["bram"])
        set_hp(st, "bram", 0)
        dm["near_wipe_armed"] = False  # this test is about prompts, not the crisis
        st["active_index"] = 1
        d.settle(dm, st, spy)
        self.assertEqual(prompts[-1]["payload"]["for_actor_ids"], [])
        self.assertEqual(len(prompts), 3)
        for p in prompts:
            self.assertEqual((p["scope"], "viewer_ids" in p), ("party", False))


class ChoiceTests(unittest.TestCase):
    def test_choice_waits_in_the_room(self) -> None:
        for found, rounds in ((False, d.DWELL_ROUNDS), (True, d.MIN_ROUNDS)):
            with self.subTest(secrets_found=found):
                st = session("human")
                st["positions"]["bram"] = {"x": 10, "y": 10}
                if found:
                    for sec in MOD["secrets"]:
                        st["secrets"][sec["id"]] = {"revealed_to": ["bram"], "event_id": 1}
                dm, st, results, info = settle(st)
                self.assertEqual((st["open_choice"], results, info["stopped"]), (None, [], "human_turn"))
                for i in range(rounds):
                    self.assertIsNone(st["open_choice"], f"opened after {i} rounds")
                    dm, st, _, _ = settle(engine().step(st, {"type": "wait", "actor_id": "bram"})["state"], dm)
                self.assertEqual(st["open_choice"], "wren-fate")
                self.assertEqual(st["choices"]["wren-fate"]["for_actor_ids"], ["bram"])
                self.assertEqual(set(st["secrets"]), {"ledger-debt", "wren-confession"})

    def test_leaving_the_room_restarts_the_wait(self) -> None:
        st = session("human")
        dm = d.new_director(st)
        st["positions"]["bram"] = {"x": 10, "y": 10}
        d._track(dm, st)
        self.assertEqual(dm["room_since"], {"wren-fate": 1})
        st["positions"]["bram"] = {"x": 10, "y": 30}
        st["turn"] = 40
        d._track(dm, st)
        self.assertEqual(dm["room_since"], {})

    def test_stalled_human_gets_the_choice(self) -> None:
        st = session("human")
        dm, st, _, _ = settle(st)
        for _ in range(d.HUMAN_STALL_ROUNDS):
            self.assertIsNone(st["open_choice"])
            dm, st, _, _ = settle(engine().step(st, {"type": "wait", "actor_id": "bram"})["state"], dm)
        self.assertEqual(st["open_choice"], "wren-fate")

    def test_choice_is_readdressed_when_its_human_falls(self) -> None:
        st = session("human", "ai", "ai")
        emit = x.choice_prompt_emit(MOD, "wren-fate")
        emit["payload"]["for_actor_ids"] = ["bram"]
        st = x.emit_dm_hook(st, emit)["state"]
        set_hp(st, "bram", 0)
        st["active_index"] = 1
        dm, st, results, info = settle(st)
        self.assertEqual(info["stopped"], "ended")
        self.assertEqual(dm["outcome"]["outcome"], "resolved")
        prompts = [h for r in results for h in r["hooks"] if h["hook"] == "choice_prompt"]
        self.assertEqual([h["payload"]["for_actor_ids"] for h in prompts], [[]])
        self.assertNotEqual(st["choices"]["wren-fate"]["by"], "bram")


class StatusTests(unittest.TestCase):
    def test_character_status(self) -> None:
        st = session("human", "ai", "ai")
        self.assertEqual(d.statuses(st), dict.fromkeys(IDS, "up"))
        set_hp(st, "talia", 0)
        set_hp(st, "aldric", 0, alive=False)
        self.assertEqual(d.statuses(st), {"bram": "up", "talia": "stable", "aldric": "dead"})
        st["departed"] = ["bram"]
        self.assertEqual(d.character_status(st, "bram"), "escaped")
        st["departed"] = ["aldric"]
        self.assertEqual(d.character_status(st, "aldric"), "dead", "a death is never softened")
        st = in_combat("human", "ai", "ai")
        set_hp(st, "talia", 0)
        set_hp(st, "aldric", 0, successes=3)
        self.assertEqual(d.statuses(st), {"bram": "up", "talia": "dying", "aldric": "stable"})

    def test_party_status(self) -> None:
        def status(*hp: int) -> str:
            st = session("human", "ai", "ai")
            for pid, v in zip(IDS, hp):
                set_hp(st, pid, v * st["carryover"][pid]["hp_max"] // 100)
            return d.party_status(st)

        self.assertEqual(status(100, 100, 100), "healthy")
        self.assertEqual(status(50, 100, 100), "in_danger")
        self.assertEqual(status(0, 100, 100), "in_danger")
        self.assertEqual(status(0, 0, 100), "near_wipe")
        self.assertEqual(status(20, 20, 20), "near_wipe")
        self.assertEqual(status(0, 0, 0), "wiped")

    def test_nobody_up_outside_combat_ends_in_the_dm_layer(self) -> None:
        for departed, want in (([], "wiped"), (["talia"], "retreated")):
            st = session("human", "ai")
            set_hp(st, "bram", 0)
            if departed:
                st["departed"] = departed
            else:
                set_hp(st, "talia", 0, alive=False)
            digest = x.session_digest(st)
            dm, end, _, _ = settle(st)
            self.assertEqual((dm["outcome"]["outcome"], dm["outcome"]["cause"]), (want, "party_down"))
            self.assertEqual(dm["outcome"]["fallen"], [] if departed else ["talia"])
            self.assertEqual(dm["outcome"]["left_behind"], ["bram"] if departed else [])
            self.assertEqual(x.session_digest(end), digest)


class CrisisTests(unittest.TestCase):
    def crisis(self, *seats: str, down: tuple[str, ...] = (), dead: tuple[str, ...] = ()) -> tuple[dict[str, Any], dict[str, Any]]:
        st = session(*seats)
        for pid in down:
            set_hp(st, pid, 0)
        for pid in dead:
            set_hp(st, pid, 0, alive=False)
        st["active_index"] = next(i for i, p in enumerate(st["party"]) if d.character_status(st, p["id"]) == "up")
        dm, st, _, info = settle(st)
        self.assertEqual(info["stopped"], "decision")
        return dm, st

    def test_ally_death_opens_once_at_once_outside_combat(self) -> None:
        dm, st = self.crisis("human", "human", "ai", dead=("aldric",))
        self.assertEqual(dm["decision"]["triggers"], [{"kind": "ally_dead", "actor_id": "aldric"}])
        self.assertEqual(dm["decision"]["voters"], ["bram", "talia"], "AI seats and the dead don't vote")
        dm = d.decide(dm, st, "bram", "crisis-1", "continue")
        self.assertIsNotNone(dm["decision"], "1 of 2 is not a majority")
        dm = d.decide(dm, st, "talia", "crisis-1", "continue")
        dm, st, _, info = settle(st, dm)
        self.assertEqual((dm["decision"], dm["retreat"], info["stopped"]), (None, None, "human_turn"))
        self.assertEqual([q["result"] for q in dm["decisions"]], ["continue"])

    def test_tie_means_retreat_and_majority_wins(self) -> None:
        dm, st = self.crisis("human", "human", "ai", dead=("aldric",))
        dm = d.decide(dm, st, "bram", "crisis-1", "continue")
        dm = d.decide(dm, st, "talia", "crisis-1", "retreat")
        self.assertEqual(dm["decisions"][-1]["result"], "retreat")
        self.assertEqual(dm["retreat"]["cause"], "decision")

        st = session("human", "human", "human")
        for p in IDS:
            set_hp(st, p, 1)
        for votes, want in ((("continue", "retreat", "continue"), "continue"), (("retreat", "continue", "retreat"), "retreat")):
            dm, st2, _, _ = settle(st)
            self.assertEqual(dm["decision"]["triggers"], [{"kind": "near_wipe", "actor_id": None}])
            for pid, v in zip(IDS, votes):
                dm = d.decide(dm, st2, pid, "crisis-1", v)
            self.assertEqual(dm["decisions"][-1]["result"], want)

    def test_near_wipe_fires_again_only_after_recovery(self) -> None:
        dm, st = self.crisis("human", "ai", down=("talia",))
        dm = d.decide(dm, st, "bram", "crisis-1", "continue")
        dm, st, _, _ = settle(st, dm)
        self.assertIsNone(dm["decision"])
        healed = copy.deepcopy(st)
        set_hp(healed, "talia", 5)
        set_hp(healed, "bram", healed["carryover"]["bram"]["hp_max"])
        d._track(dm, healed)
        self.assertTrue(dm["near_wipe_armed"])
        d._track(dm, st)
        self.assertEqual(list(dm["pending"]), ["near_wipe"])

    def test_downed_or_dead_human_still_decides_and_the_run_ends(self) -> None:
        for kw in ({"down": ("bram", "talia")}, {"dead": ("bram",)}):
            for option in ("continue", "retreat", "give_up"):
                with self.subTest(option=option, **kw):
                    dm, st = self.crisis("human", "ai", "ai", **kw)
                    self.assertEqual(dm["decision"]["voters"], ["bram"])
                    dm = d.decide(dm, st, "bram", "crisis-1", option)
                    for _ in range(6):  # later triggers may ask again
                        dm, st, _, info = settle(st, dm)
                        if info["stopped"] != "decision":
                            break
                        dm = d.decide(dm, st, "bram", dm["decision"]["id"], option)
                    self.assertEqual(info["stopped"], "ended")
                    if option == "retreat":
                        self.assertEqual((dm["outcome"]["outcome"], st["resolution"]["outcome"]), ("retreated", "retreat"))
                        self.assertEqual(dm["outcome"]["left_behind"], list(kw.get("down", ())))
                        self.assertEqual(dm["outcome"]["arc_stage"], "setup", "a retreat doesn't resolve the arc")
                    self.assertEqual(dm["outcome"]["fallen"][: len(kw.get("dead", ()))], list(kw.get("dead", ())))

    def test_combat_decision_waits_for_the_round_to_end(self) -> None:
        st = in_combat("human", "human", "human")
        dm = d.new_director(st)
        d._pump(dm, st, engine())
        set_hp(st, "aldric", 0, alive=False)
        d._track(dm, st)
        self.assertIn("ally_dead:aldric", dm["pending"])
        due = d._due(dm, st, engine())
        self.assertNotEqual((due or ("",))[0], "decide", "not in the middle of the round")
        st["combat"]["state"]["round"] += 1
        d._pump(dm, st, engine())
        self.assertEqual(dm["decision"]["triggers"][0], {"kind": "ally_dead", "actor_id": "aldric"})

        # A death found in the very step that ended the round opens at that boundary.
        st = in_combat("human", "human", "human")
        dm = d.new_director(st)
        d._pump(dm, st, engine())
        set_hp(st, "aldric", 0, alive=False)
        st["combat"]["state"]["round"] += 1
        d._pump(dm, st, engine())
        self.assertIsNotNone(dm["decision"])

    def test_combat_retreat_waits_and_never_moves_tokens(self) -> None:
        st = in_combat("human", "human", "ai")
        dm = d.new_director(st)
        dm["retreat"] = {"cause": "decision", "blocked": 0}
        ps = d.player_state(dm, st, "bram", engine())
        self.assertEqual(ps["retreat"], {"can_leave_now": False, "next_intent": None})
        digest = x.session_digest(st)
        with mock.patch.object(d, "_withdraw", side_effect=AssertionError("no withdrawal in combat")):
            settle(st, dm)
        self.assertEqual(x.session_digest(st), digest)

    def test_human_next_step_and_ai_follow_through_the_exit(self) -> None:
        st = session("human", "ai", "ai")
        dm = d.new_director(st)
        dm["retreat"] = {"cause": "decision", "blocked": 0}
        step = d.player_state(dm, st, "bram", engine())["retreat"]["next_intent"]
        self.assertEqual(step, {"type": "retreat", "actor_id": "bram", "exit_id": "stair-up"})
        dm, end, results, info = settle(engine().step(st, step)["state"], dm)
        self.assertEqual((info["stopped"], dm["outcome"]["outcome"]), ("ended", "retreated"))
        self.assertEqual({e["type"] for r in results for e in r["events"]} - {"mode_changed", "dm_hook"}, {"retreated"})
        self.assertTrue(x.replay_exploration(x.build_trace(end), MOD, tw.rules())["deterministic_match"])
        # With no order at all, AI seats still follow the only human out.
        dm, _, _, _ = settle(engine().step(st, step)["state"])
        self.assertEqual(dm["outcome"]["outcome"], "retreated")

    def test_blocked_retreat_is_dropped_and_play_goes_on(self) -> None:
        st = session("ai", "ai", "ai")
        dm = d.new_director(st)
        dm["retreat"] = {"cause": "decision", "blocked": 0}
        with mock.patch.object(d, "_withdraw", return_value=None):
            dm, end, _, info = settle(st, dm)
        self.assertTrue(dm["retreat_failed"])
        self.assertEqual((info["stopped"], end["mode"]), ("ended", "ended"))

    def test_no_exit_means_no_retreat_option(self) -> None:
        st = session("human", "ai")
        st["module"]["rooms"][0]["exits"] = []
        set_hp(st, "talia", 0, alive=False)
        dm, st, _, _ = settle(st)
        self.assertEqual(dm["decision"]["options"], ["continue", "give_up"])
        with self.assertRaises(d.DecisionError) as cm:
            d.decide(dm, st, "bram", "crisis-1", "retreat")
        self.assertEqual(cm.exception.status, 400)

    def test_headless_party_is_never_asked(self) -> None:
        st = session("ai", "ai")
        set_hp(st, "talia", 0, alive=False)
        dm, _, _, info = settle(st)
        self.assertEqual(info["stopped"], "ended")
        self.assertEqual(dm["decisions"][0]["result"], "not_asked")
        self.assertIn("talia", dm["outcome"]["fallen"])


class NarratedPathTests(unittest.TestCase):
    """Start and intent commit engine and director steps, and each must narrate all of them
    (#237 + #238). The decision path is in `DecisionRouteTests`."""

    BEATS = ("scene_enter", "encounter_start", "arc_stage_changed")

    def live(self, *seats: str) -> tw._Live:
        module = copy.deepcopy(MOD)  # the guard door stands open, so the first move starts the fight
        next(o for o in module["objects"] if o["id"] == "door-guard")["start_state"] = "open"
        module["start"]["positions"] = [{"x": 20, "y": 30}, {"x": 15, "y": 30}, {"x": 15, "y": 35}]
        live = live_director([{"seat_id": p, "prefab_id": p, "seat": s} for p, s in zip(IDS, seats)], module)
        self.addCleanup(live.close)
        self.leaks = tw.LeakChecker(self, live)
        self.leaks.check_new()
        return live

    def told(self, live: tw._Live, viewer: str) -> list[dict[str, Any]]:
        _, view = live.api("GET", f"/api/dm/view?viewer={viewer}", viewer=viewer)
        self.leaks.check_new()
        ids = [w["line"]["event_id"] for w in view["narration"]]
        self.assertEqual(ids, sorted(ids))
        self.assertLessEqual(ids[-1], view["view"]["event_id"])
        self.assertEqual(len({w["line"]["request_id"] for w in view["narration"]}), len(ids))
        return view["narration"]

    def test_start_narrates_the_steps_taken_before_the_first_human_turn(self) -> None:
        live = self.live("ai", "human", "human")
        self.assertIn("encounter_start", [h["hook"] for h in live.game.state["hooks"]])
        for viewer in ("talia", "aldric"):
            beats = [w["beat"] for w in self.told(live, viewer) if w["line"]["event_id"] > 1]
            for beat in self.BEATS:
                self.assertEqual(beats.count(beat), 1, (viewer, beat))

    def test_intent_narrates_its_own_step_and_the_directors(self) -> None:
        live = self.live("human", "human", "ai")
        before = {v: len(self.told(live, v)) for v in ("bram", "talia")}
        status, body = live.intent({"type": "move", "actor_id": "bram", "to": {"x": 30, "y": 30}})
        self.assertEqual(status, 200, body)
        self.leaks.check_new()
        for viewer in ("bram", "talia"):
            new = self.told(live, viewer)[before[viewer] :]
            for beat in self.BEATS:
                self.assertEqual([w["beat"] for w in new].count(beat), 1, (viewer, beat))
            if viewer == "bram":
                self.assertEqual(new, body["narration"])


class DecisionRouteTests(unittest.TestCase):
    SEATS = [
        {"seat_id": "bram", "prefab_id": "bram", "seat": "human"},
        {"seat_id": "talia", "prefab_id": "talia", "seat": "human"},
        {"seat_id": "aldric", "prefab_id": "aldric", "seat": "ai"},
    ]

    def setUp(self) -> None:
        self.live = live_director(self.SEATS)
        self.addCleanup(self.live.close)
        self.leaks = tw.LeakChecker(self, self.live)

    def post(self, body: Any, viewer: str = "bram") -> tuple[int, Any]:
        out = self.live.api("POST", "/api/dm/decision", body, viewer=viewer)
        self.leaks.check_new()
        return out

    def open_crisis(self) -> None:
        game = self.live.game
        set_hp(game.state, "aldric", 0, alive=False)
        game.state, _, _ = game._settle(game.state)
        self.assertEqual(game.director["decision"]["id"], "crisis-1")

    def test_before_start(self) -> None:
        live = tw._Live()
        self.addCleanup(live.close)
        live.game.dm_stub = False
        self.assertEqual(live.api("POST", "/api/dm/decision", decide_body())[0], 409)

    def test_bad_bodies_are_4xx_and_change_nothing(self) -> None:
        self.open_crisis()
        game = self.live.game
        before = json.dumps([game.state, game.director], sort_keys=True)
        cases: list[tuple[Any, int]] = [
            ({}, 400),
            ({"viewer": "bram", "option": "give_up"}, 400),
            ({**decide_body(), "extra": 1}, 400),
            (decide_body(viewer="aldric"), 403),
            (decide_body(viewer="goblin-a"), 403),
            (decide_body(viewer="table"), 403),
            (decide_body(viewer=["bram"]), 403),
            (decide_body(viewer=None), 403),
            (decide_body("bram", "crisis-1", "fly"), 400),
            (decide_body("bram", "crisis-1", ["continue"]), 400),
            (decide_body("bram", "crisis-1", {"a": 1}), 400),
            (decide_body("bram", "crisis-1", None), 400),
            (decide_body("bram", "crisis-1", "\ud800"), 400),
            (decide_body("bram", ["crisis-1"], "continue"), 400),
            (decide_body("bram", 1, "continue"), 400),
            (decide_body("bram", "x" * 500, "continue"), 400),
            (decide_body("bram", None, "continue"), 409),
            (decide_body("bram", "crisis-0", "retreat"), 409),
            (decide_body("bram", "crisis-2", "give_up"), 409),
        ]
        for body, want in cases:
            status, reply = self.post(body)
            self.assertEqual(status, want, (body, reply))
            self.assertIsInstance(reply["error"], str)
        for raw in (b"{", b"[]", b"\xff", b'{"viewer":' + b"[" * 300 + b"]" * 300 + b"}"):
            self.assertIn(self.live.api("POST", "/api/dm/decision", raw_body=raw)[0], range(400, 500))
        self.assertEqual(self.live.api("GET", "/api/dm/decision")[0], 405)
        raw_body = json.dumps(decide_body()).encode()
        headers = {"Content-Type": "application/json", "Origin": self.live.origin}
        self.assertEqual(self.live.raw("POST", "/api/dm/decision", body=raw_body, headers=headers)[0], 401)
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.live.token}"}
        self.assertEqual(self.live.raw("POST", "/api/dm/decision", body=raw_body, headers=headers)[0], 403)
        self.assertEqual(json.dumps([game.state, game.director], sort_keys=True), before)

    def test_vote_flow_pauses_play_and_hides_votes(self) -> None:
        self.open_crisis()
        self.assertEqual(self.live.intent({"type": "wait", "actor_id": "bram"})[0], 409)
        status, body = self.post(decide_body("bram", "crisis-1", "continue"))
        self.assertEqual(status, 200, body)
        dec = body["director"]["decision"]
        self.assertEqual(set(dec), {"id", "triggers", "options", "can_answer", "waiting_on"})
        self.assertEqual((dec["can_answer"], dec["waiting_on"]), (False, ["talia"]))
        self.assertEqual(self.post(decide_body("bram", "crisis-1", "retreat"))[0], 409)  # already answered
        _, view = self.live.api("GET", "/api/dm/view?viewer=talia", viewer="talia")
        self.assertTrue(view["director"]["decision"]["can_answer"])
        status, body = self.post(decide_body("talia", "crisis-1", "retreat"), "talia")
        self.assertIsNone(body["director"]["decision"])
        self.assertTrue(body["director"]["retreat"]["can_leave_now"])
        self.assertEqual(self.post(decide_body("talia", "crisis-1", "continue"), "talia")[0], 409)  # stale
        for _ in range(8):  # both humans walk out with the steps they are offered
            if self.live.game.director["outcome"]:
                break
            who = x.active_actor(self.live.game.state)
            _, view = self.live.api("GET", f"/api/dm/view?viewer={who}", viewer=who)
            self.assertEqual(self.live.intent(view["director"]["retreat"]["next_intent"], who)[0], 200)
            self.leaks.check_new()
        outcome = self.live.game.director["outcome"]
        self.assertEqual((outcome["outcome"], outcome["fallen"]), ("retreated", ["aldric"]))
        self.assertEqual(self.post(decide_body())[0], 409)  # over

    def test_decision_beats_reach_every_human_chronicle_once(self) -> None:
        """A decision's steps skip DMGame.intent, so `_reply` must narrate them (#237 + #238)."""
        game = self.live.game
        set_hp(game.state, "talia", 0, alive=False)
        game.state["active_index"] = 2  # Aldric (AI) acts as soon as the decision closes
        game.state, _, _ = game._settle(game.state)
        before = {v: len(game.view(v)["narration"]) for v in ("bram", "talia")}
        status, body = self.post(decide_body("bram", "crisis-1", "retreat"))
        self.assertEqual(status, 200, body)
        self.assertIn("retreat", [h["hook"] for h in body["hooks"]])
        self.assertEqual([w["beat"] for w in body["narration"]].count("retreat"), 1)
        for viewer in ("bram", "talia"):
            _, view = self.live.api("GET", f"/api/dm/view?viewer={viewer}", viewer=viewer)
            self.leaks.check_new()
            new = view["narration"][before[viewer] :]
            self.assertEqual([w["beat"] for w in new].count("retreat"), 1, viewer)
            ids = [w["line"]["event_id"] for w in view["narration"]]
            self.assertEqual(ids, sorted(ids))
            self.assertLessEqual(ids[-1], view["view"]["event_id"])
            if viewer == "bram":
                self.assertEqual(new, body["narration"])

    def test_say_pauses_with_play(self) -> None:
        """Free text proposes nothing that `intent` would refuse: in a decision, or after give-up."""
        say = {"viewer": "bram", "text": "open the door"}
        self.assertEqual(self.live.api("POST", "/api/dm/say", say)[0], 200)
        self.open_crisis()
        for error in ("Answer the open decision first.", "The run is over."):
            before = x.session_digest(self.live.game.state)
            status, body = self.live.api("POST", "/api/dm/say", say)
            self.leaks.check_new()
            self.assertEqual((status, body["error"]), (409, error))
            self.assertEqual(x.session_digest(self.live.game.state), before)
            if error != "The run is over.":
                self.assertEqual(self.post(decide_body())[0], 200)

    def test_non_voter_may_only_give_up(self) -> None:
        set_hp(self.live.game.state, "talia", 0)
        self.open_crisis()
        self.assertEqual(self.live.game.director["decision"]["voters"], ["bram"])
        self.assertEqual(self.post(decide_body("talia", "crisis-1", "continue"), "talia")[0], 403)
        self.assertEqual(self.post(decide_body("talia", "crisis-1", "give_up"), "talia")[0], 200)
        self.assertEqual(self.live.game.director["decisions"][-1]["result"], "give_up")

    def test_give_up_any_time_leaves_the_engine_alone(self) -> None:
        self.live.intent({"type": "wait", "actor_id": "bram"})
        self.assertEqual(x.active_actor(self.live.game.state), "talia")
        before = x.session_digest(self.live.game.state)
        log = copy.deepcopy(self.live.game.state["log"])
        status, body = self.post(decide_body("bram", None, "give_up"))  # not Bram's turn
        self.assertEqual(status, 200, body)
        self.assertEqual((body["director"]["outcome"]["outcome"], body["mode"], body["hooks"]), ("gave_up", "exploration", []))
        self.assertIsNone(body["director"]["outcome"]["resolution_id"])
        status, reply = self.live.intent({"type": "wait", "actor_id": "talia"}, "talia")
        self.assertEqual((status, reply["error"]), (409, "The run is over."))
        self.assertEqual(self.post(decide_body())[0], 409)
        self.live.api("GET", "/api/dm/view?viewer=talia", viewer="talia")
        self.leaks.check_new()
        self.assertEqual(x.session_digest(self.live.game.state), before)
        self.assertEqual(self.live.game.state["log"], log)
        self.assertTrue(x.replay_exploration(x.build_trace(self.live.game.state), MOD, tw.rules())["deterministic_match"])

    def test_give_up_mid_combat(self) -> None:
        st = in_combat("human", "ai", "ai")
        digest = x.session_digest(st)
        dm = d.decide(d.new_director(st), st, "bram", None, "give_up")
        dm, end, results, _ = settle(st, dm)
        self.assertEqual((dm["outcome"]["outcome"], results, end["mode"]), ("gave_up", [], "combat"))
        self.assertEqual(x.session_digest(end), digest)

    def test_outcome_lists_only_the_viewers_secrets(self) -> None:
        game = self.live.game
        game.state["secrets"]["ledger-debt"] = {"revealed_to": ["talia"], "event_id": 1}
        _, body = self.post(decide_body())
        self.assertEqual(body["director"]["outcome"]["secrets_revealed"], [])
        self.assertNotIn("ledger-debt", json.dumps(body))
        _, view = self.live.api("GET", "/api/dm/view?viewer=talia", viewer="talia")
        self.assertEqual(view["director"]["outcome"]["secrets_revealed"], ["ledger-debt"])
        self.assertEqual(set(view["director"]), {"arc_stage", "party_status", "characters", "decision", "retreat", "outcome"})
        self.assertEqual(game.director["outcome"]["secrets_revealed"], ["ledger-debt"])

    def test_crisis_script_is_served(self) -> None:
        status, _, body = self.live.raw("GET", "/dm/dm-crisis.js")
        self.assertEqual(status, 200)
        self.assertIn(b"createCrisisPanel", body)


if __name__ == "__main__":
    unittest.main()
