"""Tests for wiring human_reactions through web tabletop, Custom Builder, and dungeon play (#159)."""

from __future__ import annotations

import json
import threading
import unittest
from http.client import HTTPConnection
from typing import Any

from srd2024.arena.builder import compile_launch_payload, normalize_builder_payload
from srd2024.arena.dungeon import replay_dungeon, run_interactive_dungeon
from srd2024.arena.web_server import (
    TabletopConfig,
    TabletopServer,
    TabletopSession,
    build_parser as build_web_parser,
    config_from_args,
)
from srd2024.engine.store import RulesStore
from srd2024.runtime.arena_bridge import build_arena_parser


def _shields_by(transcript: dict[str, Any], cid: str) -> int:
    return sum(
        1
        for a in transcript.get("actions") or []
        for e in a.get("events") or []
        if e.get("type") == "spell_cast" and e.get("actor_id") == cid and e.get("spell") == "shield"
    )


def _mini_dungeon(rules: RulesStore) -> dict[str, Any]:
    """Small 2-room custom dungeon with a human Wizard (Shield prepared) + AI Fighter."""
    return {
        "id": "mini-reactions-keep",
        "name": "Mini Reactions Keep",
        "tier": 1,
        "party_level": 1,
        "allow_short_rest_between_rooms": True,
        "party": [
            {
                "id": "pc-talia",
                "spec": {
                    "name": "Talia Spark",
                    "class": "wizard",
                    "level": 1,
                    "species": "human",
                    "background": "sage",
                    "ability_method": "standard_array",
                    "base_abilities": {"str": 8, "dex": 14, "con": 13, "int": 15, "wis": 12, "cha": 10},
                    "background_asi": {"int": 2, "con": 1},
                    "origin_feat": "magic-initiate",
                    "extra_origin_feat": "alert",
                    "cantrips": ["fire-bolt", "ray-of-frost", "mage-hand"],
                    "prepared_spells": ["shield", "magic-missile", "mage-armor", "sleep"],
                    "equipment": {"armor": None, "shield": False, "weapons": ["quarterstaff"]},
                },
            },
            {
                "id": "pc-bram",
                "spec": {
                    "name": "Bram Ironhand",
                    "class": "fighter",
                    "level": 1,
                    "species": "human",
                    "background": "soldier",
                    "ability_method": "standard_array",
                    "base_abilities": {"str": 15, "dex": 12, "con": 14, "int": 8, "wis": 13, "cha": 10},
                    "background_asi": {"str": 2, "con": 1},
                    "origin_feat": "savage-attacker",
                    "extra_origin_feat": "alert",
                    "fighting_style": "defense",
                    "equipment": {"armor": "chain-mail", "shield": True, "weapons": ["longsword"]},
                    "weapon_mastery_weapons": ["longsword"],
                },
            },
        ],
        "rooms": [
            {
                "id": "room-1",
                "name": "Entry Hall",
                "max_rounds": 4,
                "party_spawns": {"pc-talia": {"x": 0, "y": 0}, "pc-bram": {"x": 0, "y": 5}},
                "enemies": [{"id": "mon-goblin-1", "monster": "goblin-warrior", "position": {"x": 15, "y": 0}}],
            },
            {
                "id": "room-2",
                "name": "Inner Chamber",
                "max_rounds": 4,
                "party_spawns": {"pc-talia": {"x": 0, "y": 0}, "pc-bram": {"x": 0, "y": 5}},
                "enemies": [{"id": "mon-goblin-2", "monster": "goblin-warrior", "position": {"x": 15, "y": 0}}],
            },
        ],
    }


def _builder_payload(*, mode: str = "encounter", human_reactions: Any = "manual") -> dict[str, Any]:
    rooms = [
        {
            "id": "room-1",
            "name": "Hall",
            "map_preset": "open-hall",
            "width_ft": 40,
            "height_ft": 30,
            "max_rounds": 3,
            "enemies": [{"monster": "goblin-warrior", "count": 1}],
        }
    ]
    if mode == "dungeon":
        rooms.extend(
            [
                {
                    "id": "room-2",
                    "name": "Crypt",
                    "map_preset": "open-hall",
                    "width_ft": 40,
                    "height_ft": 30,
                    "max_rounds": 3,
                    "enemies": [{"monster": "goblin-warrior", "count": 1}],
                },
                {
                    "id": "room-3",
                    "name": "Sanctum",
                    "map_preset": "open-hall",
                    "width_ft": 40,
                    "height_ft": 30,
                    "max_rounds": 3,
                    "enemies": [{"monster": "goblin-warrior", "count": 1}],
                },
            ]
        )
    return {
        "mode": mode,
        "name": "Reactions Test Build",
        "party": [
            {
                "id": "pc-1",
                "spec": {
                    "name": "Talia Spark",
                    "class": "wizard",
                    "level": 1,
                    "species": "human",
                    "background": "sage",
                    "ability_method": "standard_array",
                    "base_abilities": {"str": 8, "dex": 14, "con": 13, "int": 15, "wis": 12, "cha": 10},
                    "background_asi": {"int": 2, "con": 1},
                    "origin_feat": "magic-initiate",
                    "extra_origin_feat": "alert",
                    "cantrips": ["fire-bolt", "ray-of-frost", "mage-hand"],
                    "prepared_spells": ["shield", "magic-missile", "mage-armor", "sleep"],
                    "equipment": {"armor": None, "shield": False, "weapons": ["quarterstaff"]},
                },
            },
            {
                "id": "pc-2",
                "spec": {
                    "name": "Bram Ironhand",
                    "class": "fighter",
                    "level": 1,
                    "species": "human",
                    "background": "soldier",
                    "ability_method": "standard_array",
                    "base_abilities": {"str": 15, "dex": 12, "con": 14, "int": 8, "wis": 13, "cha": 10},
                    "background_asi": {"str": 2, "con": 1},
                    "origin_feat": "savage-attacker",
                    "extra_origin_feat": "alert",
                    "fighting_style": "defense",
                    "equipment": {"armor": "chain-mail", "shield": True, "weapons": ["longsword"]},
                    "weapon_mastery_weapons": ["longsword"],
                },
            },
        ],
        "rooms": rooms,
        "play_as": "pc-1",
        "party_agent": "heuristic-tactical",
        "enemy_agent": "heuristic-tactical",
        "seed": 7,
        "allow_short_rest": False,
        "human_reactions": human_reactions,
    }


class _LiveWeb:
    def __init__(self, config: TabletopConfig, rules: RulesStore) -> None:
        self.session = TabletopSession(config, rules=rules)
        self.server = TabletopServer(self.session, port=0)
        self.port = self.server.port
        self.token = self.server.token
        self.origin = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.session.shutdown()
        self.server.shutdown()
        self.server.server_close()

    def api(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        conn = HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = {
            "Host": f"127.0.0.1:{self.port}",
            "Authorization": f"Bearer {self.token}",
            "Origin": self.origin,
            "Sec-Fetch-Site": "same-origin",
        }
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(payload))
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        conn.close()
        return resp.status, json.loads(raw)


class TestWebAndDungeonHumanReactions(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def test_cli_flags_for_dungeon_play_and_srd_web(self) -> None:
        arena_parser = build_arena_parser()
        self.assertEqual(arena_parser.parse_args(["dungeon-play", "ashfall-keep"]).human_reactions, "manual")
        for pol in ("manual", "conserve", "auto", "none"):
            args = arena_parser.parse_args(["dungeon-play", "ashfall-keep", "--human-reactions", pol])
            self.assertEqual(args.human_reactions, pol)

        web_parser = build_web_parser()
        default_cfg = config_from_args(web_parser.parse_args(["goblin-ambush"]))
        self.assertEqual(default_cfg.human_reactions, "manual")
        for pol in ("manual", "conserve", "auto", "none"):
            cfg = config_from_args(web_parser.parse_args(["goblin-ambush", "--human-reactions", pol]))
            self.assertEqual(cfg.human_reactions, pol)

        with self.assertRaises(ValueError):
            TabletopSession(TabletopConfig(scenario="goblin-ambush", human_reactions="invalid"), rules=self.rules)

    def test_dungeon_interactive_propagates_human_reactions_and_replays(self) -> None:
        dg = _mini_dungeon(self.rules)
        with self.assertRaises(ValueError):
            run_interactive_dungeon(
                dg,
                rules=self.rules,
                play_as="pc-talia",
                human_reactions="sometimes",
                input_fn=lambda _p: "e",
                output_fn=lambda _m: None,
            )

        for pol in ("manual", "conserve", "auto"):
            trace = run_interactive_dungeon(
                dg,
                rules=self.rules,
                play_as="pc-talia",
                human_reactions=pol,
                allow_short_rest=False,
                input_fn=lambda _p: "e",
                output_fn=lambda _m: None,
                seed=7,
            )
            self.assertEqual(trace["config"]["human_reactions"], pol)
            self.assertGreaterEqual(len(trace["rooms"]), 1)
            for room in trace["rooms"]:
                combs = room["initial_state"]["combatants"]
                self.assertEqual(combs["pc-talia"]["reaction_policy"], pol)
                self.assertEqual(combs["pc-bram"]["reaction_policy"], "conserve")
                self.assertEqual(room["config"]["human_reactions"], pol)
            rep = replay_dungeon(trace, self.rules)
            self.assertTrue(rep["deterministic_match"], rep.get("diffs"))

    def test_web_single_encounter_surfaces_policy_respects_manual_vs_auto_and_restarts(self) -> None:
        # Across seeds 1..8, manual never auto-casts Shield for human Talia while auto does.
        manual_shields = 0
        auto_shields = 0
        for seed in range(1, 9):
            for pol in ("manual", "auto"):
                live = _LiveWeb(
                    TabletopConfig(
                        scenario="goblin-ambush",
                        play_as="pc-talia",
                        seed=seed,
                        max_rounds=3,
                        human_reactions=pol,
                    ),
                    self.rules,
                )
                try:
                    status, started = live.api("POST", "/api/start", {})
                    self.assertEqual(status, 200, started)
                    st = started["state"]
                    self.assertEqual(st["human_reactions"], pol)
                    if st["status"] == "awaiting_input":
                        self.assertEqual(st["view"]["self"]["reaction_policy"], pol)
                    for _ in range(40):
                        if st["status"] != "awaiting_input":
                            break
                        _, res = live.api("POST", "/api/action", {"kind": "end_turn"})
                        st = res["state"]
                    self.assertEqual(st["status"], "finished")
                    assert live.session.transcript is not None
                    self.assertEqual(live.session.transcript["config"]["human_reactions"], pol)
                    c = _shields_by(live.session.transcript, "pc-talia")
                    if pol == "manual":
                        manual_shields += c
                    else:
                        auto_shields += c

                    # Verify /api/restart preserves human_reactions on seed 1.
                    if seed == 1 and pol == "auto":
                        r_status, restarted = live.api("POST", "/api/restart", {})
                        self.assertEqual(r_status, 200, restarted)
                        self.assertEqual(restarted["state"]["human_reactions"], "auto")
                finally:
                    live.close()

        self.assertEqual(manual_shields, 0)
        self.assertGreater(auto_shields, 0)

    def test_builder_launch_validates_propagates_and_preserves_on_edit(self) -> None:
        # Compile-level validation.
        for pol in ("manual", "conserve", "auto", "none"):
            compiled = compile_launch_payload(_builder_payload(human_reactions=pol), self.rules)
            self.assertEqual(compiled["human_reactions"], pol)
            norm = normalize_builder_payload(_builder_payload(human_reactions=pol), self.rules)
            self.assertEqual(norm["human_reactions"], pol)

        with self.assertRaises(ValueError):
            compile_launch_payload(_builder_payload(human_reactions="sometimes"), self.rules)
        with self.assertRaises(KeyError):
            compile_launch_payload(_builder_payload(human_reactions=123), self.rules)

        # Live builder HTTP endpoint: reject bad policy, launch dungeon with conserve, finish, Edit & Rerun keeps conserve.
        live = _LiveWeb(TabletopConfig(builder_mode=True), self.rules)
        try:
            bad_status, bad_body = live.api("POST", "/api/builder/launch", _builder_payload(human_reactions="sometimes"))
            self.assertEqual(bad_status, 422, bad_body)

            bad_type_status, bad_type_body = live.api("POST", "/api/builder/launch", _builder_payload(human_reactions=99))
            self.assertEqual(bad_type_status, 400, bad_type_body)

            status, launched = live.api("POST", "/api/builder/launch", _builder_payload(mode="dungeon", human_reactions="conserve"))
            self.assertEqual(status, 200, launched)
            st = launched["state"]
            self.assertEqual(st["human_reactions"], "conserve")
            if st["status"] == "awaiting_input":
                self.assertEqual(st["view"]["self"]["reaction_policy"], "conserve")

            for _ in range(120):
                if st["status"] != "awaiting_input":
                    break
                _, res = live.api("POST", "/api/action", {"kind": "end_turn"})
                st = res["state"]
            self.assertEqual(st["status"], "finished")
            assert live.session.transcript is not None
            self.assertEqual(live.session.transcript["kind"], "dungeon_trace")
            self.assertEqual(live.session.transcript["config"]["human_reactions"], "conserve")
            for room in live.session.transcript["rooms"]:
                self.assertEqual(room["initial_state"]["combatants"]["pc-1"]["reaction_policy"], "conserve")
                self.assertEqual(room["initial_state"]["combatants"]["pc-2"]["reaction_policy"], "conserve")
            rep = replay_dungeon(live.session.transcript, self.rules)
            self.assertTrue(rep["deterministic_match"], rep.get("diffs"))

            # Edit & Rerun returns builder_state with human_reactions preserved.
            e_status, edited = live.api("POST", "/api/builder/edit", {})
            self.assertEqual(e_status, 200, edited)
            self.assertEqual(edited["builder_state"]["human_reactions"], "conserve")
        finally:
            live.close()


if __name__ == "__main__":
    unittest.main()
