"""Milestone 6.4: Custom Party & Encounter Builder (`builder.py` + `web_server.py`).

Covers:
- All 120 level-parameterized PC presets (12 SRD classes x levels 1-10) compiling
  cleanly with valid=True, errors=[], warnings=[].
- Exact 5e 2024 (SRD 5.2) per-PC XP budget math (no 2014 multiplier).
- Full 341 SRD monster search/filter/pagination.
- Built-in & parameterizable map presets + #21 caps + deterministic auto-placement.
- Local 127.0.0.1 HTTP API security (401/403/405/413/422), driver allowlist,
  end-to-end single-encounter launch, 501 fallback when dungeon.py is absent,
  and CLI parity (`--builder` / no args vs `<scenario>`).
"""

from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from srd2024.arena.builder import (
    ALL_ARCHETYPES,
    MAX_BUILDER_BODY_BYTES,
    MAX_COVER,
    MAX_DIFFICULT,
    MAX_WALLS,
    auto_place_combatants,
    build_map_preset,
    build_pc_preset,
    compute_encounter_budget,
    import_builder_json,
    search_monsters,
    validate_builder_bounds_and_terrain,
    validate_pc_spec,
)
from srd2024.arena.dungeon import _BUILTIN_DUNGEONS, load_dungeon
from srd2024.arena.scenarios import load_scenario
from srd2024.arena.web_server import (
    TabletopConfig,
    TabletopServer,
    TabletopSession,
    build_parser,
    client_view,
    config_from_args,
)
from srd2024.engine.store import RulesStore


class _LiveBuilder:
    def __init__(self, config: TabletopConfig, rules: RulesStore) -> None:
        self.session = TabletopSession(config, rules=rules)
        self.server = TabletopServer(self.session, port=0)
        self.port = self.server.port
        self.token = self.server.token
        self.origin = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()

    def close(self) -> None:
        self.session.shutdown()
        self.server.shutdown()
        self.server.server_close()

    def raw(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        hdrs = {"Host": f"127.0.0.1:{self.port}"}
        hdrs.update(headers or {})
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for k, v in hdrs.items():
            if v is not None:
                conn.putheader(k, v)
        if body is not None and "Content-Length" not in hdrs:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders()
        if body is not None:
            conn.send(body)
        resp = conn.getresponse()
        data = resp.read()
        out = (resp.status, {k.lower(): v for k, v in resp.getheaders()}, data)
        conn.close()
        return out

    def api(self, method: str, path: str, payload: Any = None, **extra: str) -> tuple[int, Any]:
        headers = {"Authorization": f"Bearer {self.token}", "Origin": self.origin}
        body = None
        if method == "POST":
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload if payload is not None else {}).encode("utf-8")
        headers.update(extra)
        status, _, data = self.raw(method, path, body=body, headers=headers)
        return status, json.loads(data.decode("utf-8") or "null")


class TestBuilderEngine(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def test_all_120_pc_presets_compile_with_zero_errors_and_warnings(self) -> None:
        self.assertEqual(len(ALL_ARCHETYPES), 12)
        for arch in ALL_ARCHETYPES:
            for lvl in range(1, 11):
                spec = build_pc_preset(arch, lvl, self.rules)
                res = validate_pc_spec(spec, self.rules)
                self.assertTrue(res["valid"], f"{arch} L{lvl} invalid: {res['errors']}")
                self.assertEqual(res["errors"], [], f"{arch} L{lvl} errors")
                self.assertEqual(res["warnings"], [], f"{arch} L{lvl} warnings")
                if lvl < 3:
                    self.assertIsNone(spec["subclass"], f"{arch} L{lvl} should omit subclass")
                else:
                    self.assertIsNotNone(spec["subclass"], f"{arch} L{lvl} should set subclass")
                self.assertIsNotNone(res["statblock_summary"])

    def test_2024_xp_budget_exact_math_without_multiplier(self) -> None:
        # 4x L5 PCs -> Low 2000, Moderate 3000, High 4400 (no 2014 group multiplier).
        res = compute_encounter_budget([5, 5, 5, 5], ["ghoul", "ghoul", "ghast"], self.rules)
        self.assertEqual(res["party_xp_thresholds"], {"low": 2000, "moderate": 3000, "high": 4400})
        # ghoul=200, ghoul=200, ghast=450 -> 850 XP (< 2000 -> trivial)
        self.assertEqual(res["encounter_xp"], 850)
        self.assertEqual(res["difficulty"], "trivial")
        self.assertEqual(res["combatant_count"], 7)

        # 1x L1 PC -> Low 50, Moderate 75, High 100.
        r_low = compute_encounter_budget([1], ["goblin-warrior"], self.rules)  # 50 XP -> low
        self.assertEqual(r_low["encounter_xp"], 50)
        self.assertEqual(r_low["difficulty"], "low")
        r_high = compute_encounter_budget([1], ["goblin-warrior", "goblin-warrior"], self.rules)  # 100 XP -> high
        self.assertEqual(r_high["difficulty"], "high")
        r_deadly = compute_encounter_budget([1], ["ghoul"], self.rules)  # 200 XP -> deadly
        self.assertEqual(r_deadly["difficulty"], "deadly")

    def test_monster_catalog_covers_all_341_and_filters(self) -> None:
        all_m = search_monsters(self.rules, limit=100, offset=0)
        self.assertEqual(all_m["total"], 341)
        self.assertEqual(len(all_m["items"]), 100)

        undead = search_monsters(self.rules, creature_type="undead", cr_min=0.25, cr_max=3.0, coverage="full", limit=50)
        self.assertGreater(undead["total"], 0)
        for m in undead["items"]:
            self.assertEqual(m["creature_type"], "undead")
            self.assertEqual(m["coverage"], "full")
            self.assertGreaterEqual(m["cr"], 0.25)
            self.assertLessEqual(m["cr"], 3.0)

        q_res = search_monsters(self.rules, q="ghoul")
        self.assertTrue(any(m["slug"] == "ghoul" for m in q_res["items"]))

    def test_map_presets_caps_and_auto_placement(self) -> None:
        for pid in ("open-hall", "pillared-crypt", "chokepoint-bridge", "ruined-keep", "goblin-ambush"):
            m = build_map_preset(pid, width_ft=50, height_ft=35)
            bounds, terrain = validate_builder_bounds_and_terrain(m["bounds"], m["terrain"])
            placed = auto_place_combatants(
                ["pc-1", "pc-2", "pc-3"],
                ["e-1", "e-2", "e-3", "e-4"],
                bounds,
                terrain,
            )
            self.assertEqual(len(placed), 7)
            coords = {(p["x"], p["y"]) for p in placed.values()}
            self.assertEqual(len(coords), 7)
            wall_set = {(w[0], w[1]) for w in terrain["walls"]}
            self.assertTrue(coords.isdisjoint(wall_set))

        # Enforce terrain size caps (#21).
        b = {"min_x": 0, "min_y": 0, "max_x": 115, "max_y": 115}
        too_many_walls = [[(i % 20) * 5, (i // 20) * 5] for i in range(MAX_WALLS + 1)]
        with self.assertRaises(ValueError):
            validate_builder_bounds_and_terrain(b, {"walls": too_many_walls, "difficult_terrain": [], "cover": []})
        too_many_diff = [[(i % 20) * 5, (i // 20) * 5] for i in range(MAX_DIFFICULT + 1)]
        with self.assertRaises(ValueError):
            validate_builder_bounds_and_terrain(b, {"walls": [], "difficult_terrain": too_many_diff, "cover": []})
        too_many_cov = [{"x": (i % 20) * 5, "y": (i // 20) * 5, "kind": "half"} for i in range(MAX_COVER + 1)]
        with self.assertRaises(ValueError):
            validate_builder_bounds_and_terrain(b, {"walls": [], "difficult_terrain": [], "cover": too_many_cov})


class TestBuilderWebApiAndSecurity(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def setUp(self) -> None:
        self.live = _LiveBuilder(TabletopConfig(builder_mode=True), self.rules)

    def tearDown(self) -> None:
        self.live.close()

    def test_cli_parity_builder_vs_scenario(self) -> None:
        # No args -> builder_mode=True.
        cfg_default = config_from_args(build_parser().parse_args([]))
        self.assertTrue(cfg_default.builder_mode)
        # --builder -> builder_mode=True.
        cfg_flag = config_from_args(build_parser().parse_args(["--builder"]))
        self.assertTrue(cfg_flag.builder_mode)
        # Scenario arg -> builder_mode=False (existing auto-start parity).
        cfg_scen = config_from_args(build_parser().parse_args(["goblin-ambush"]))
        self.assertFalse(cfg_scen.builder_mode)
        self.assertEqual(cfg_scen.scenario, "goblin-ambush")

    def test_security_and_static_serving(self) -> None:
        # Builder JS files served on local loopback server.
        for path in ("/builder-model.js", "/builder-view.js"):
            status, hdrs, _ = self.live.raw("GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn("nosniff", hdrs["x-content-type-options"])

        # Missing token -> 401; wrong token -> 403; wrong origin -> 403; cross-site -> 403.
        self.assertEqual(self.live.raw("GET", "/api/builder/catalog")[0], 401)
        self.assertEqual(self.live.raw("GET", "/api/builder/monsters", headers={"Authorization": "Bearer wrong"})[0], 403)
        self.assertEqual(
            self.live.raw(
                "POST",
                "/api/builder/budget",
                body=b"{}",
                headers={"Authorization": f"Bearer {self.live.token}", "Content-Type": "application/json", "Origin": "http://evil.example"},
            )[0],
            403,
        )
        self.assertEqual(
            self.live.raw(
                "GET",
                "/api/builder/catalog",
                headers={"Authorization": f"Bearer {self.live.token}", "Sec-Fetch-Site": "cross-site"},
            )[0],
            403,
        )
        # Method mismatch -> 405.
        self.assertEqual(self.live.api("POST", "/api/builder/catalog", {})[0], 405)
        self.assertEqual(self.live.api("GET", "/api/builder/launch")[0], 405)
        # Oversized builder body -> 413.
        big = b'{"spec":{"name":"' + (b"a" * (MAX_BUILDER_BODY_BYTES + 100)) + b'"}}'
        status, _, _ = self.live.raw(
            "POST",
            "/api/builder/validate-pc",
            body=big,
            headers={
                "Authorization": f"Bearer {self.live.token}",
                "Origin": self.live.origin,
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(status, 413)

    def test_builder_endpoints_and_caps(self) -> None:
        st_code, st = self.live.api("GET", "/api/state")
        self.assertEqual(st_code, 200)
        self.assertEqual(st["status"], "builder")

        cat_code, cat = self.live.api("GET", "/api/builder/catalog")
        self.assertEqual(cat_code, 200)
        self.assertEqual(len(cat["presets"]), 12)
        self.assertEqual(cat["limits"]["max_combatants_per_encounter"], 18)
        self.assertIn("5", cat["xp_table"])
        opts = cat["character_options"]
        self.assertGreaterEqual(len(opts["armors"]), 12)
        self.assertTrue(all(a["armor_category"] != "shield" for a in opts["armors"]))
        self.assertGreaterEqual(len(opts["weapons"]), 30)
        self.assertTrue(any(w["slug"] == "longsword" and w["mastery"] == "sap" for w in opts["weapons"]))
        self.assertGreaterEqual(len(opts["fighting_styles"]), 4)
        self.assertGreaterEqual(len(opts["origin_feats"]), 4)
        self.assertGreater(len(opts["spells"]), 100)
        fighter_cls = next(c for c in opts["classes"] if c["slug"] == "fighter")
        self.assertIn("all-armor", fighter_cls["proficiencies"])
        self.assertEqual(fighter_cls["fighting_style_level"], 1)
        self.assertGreaterEqual(fighter_cls["weapon_mastery_by_level"]["5"], 4)
        wizard_cls = next(c for c in opts["classes"] if c["slug"] == "wizard")
        self.assertGreaterEqual(wizard_cls["spellcasting_by_level"]["5"]["prepared"], 9)
        human_sp = next(s for s in opts["species"] if s["slug"] == "human")
        self.assertTrue(human_sp["extra_origin_feat"])
        self.assertEqual(human_sp["size"], "Medium")
        self.assertEqual(human_sp["size_options"], ["Medium"])
        elf_sp = next(s for s in opts["species"] if s["slug"] == "elf")
        self.assertFalse(elf_sp["extra_origin_feat"])
        self.assertEqual(elf_sp["size_options"], ["Medium"])
        gnome_sp = next(s for s in opts["species"] if s["slug"] == "gnome")
        self.assertEqual(gnome_sp["size"], "Small")
        self.assertEqual(gnome_sp["size_options"], ["Small"])
        halfling_sp = next(s for s in opts["species"] if s["slug"] == "halfling")
        self.assertEqual(halfling_sp["size"], "Small")
        self.assertEqual(halfling_sp["size_options"], ["Small"])
        tiefling_sp = next(s for s in opts["species"] if s["slug"] == "tiefling")
        self.assertEqual(tiefling_sp["size_options"], ["Medium", "Small"])

        # MF1: Medium preset -> Gnome/Halfling and Small preset (Halfling Rogue) -> Elf with catalog legal sizes validate cleanly.
        for arch, target_sp in (("fighter", "gnome"), ("fighter", "halfling"), ("rogue", "elf"), ("rogue", "tiefling")):
            sp_row = next(s for s in opts["species"] if s["slug"] == target_sp)
            swapped = build_pc_preset(arch, 5, self.rules)
            swapped["species"] = target_sp
            swapped["subspecies"] = sp_row["subspecies"][0] if sp_row["subspecies"] else None
            if swapped.get("size") not in sp_row["size_options"]:
                swapped["size"] = sp_row["size_options"][0]
            if not sp_row["extra_origin_feat"]:
                swapped.pop("extra_origin_feat", None)
            sw_code, sw_val = self.live.api("POST", "/api/builder/validate-pc", {"spec": swapped})
            self.assertEqual(sw_code, 200)
            self.assertTrue(sw_val["valid"], f"{arch} -> {target_sp} failed: {sw_val['errors']}")

        # Customized PC (armor, weapons, masteries, species, background, fighting style, abilities) validates cleanly.
        custom_spec = build_pc_preset("fighter", 5, self.rules)
        custom_spec["species"] = "elf"
        custom_spec["subspecies"] = "elven-lineage-high-elf"
        custom_spec.pop("extra_origin_feat", None)
        custom_spec["background"] = "soldier"
        custom_spec["background_asi"] = {"str": 2, "con": 1}
        custom_spec["origin_feat"] = "savage-attacker"
        custom_spec["fighting_style"] = "archery"
        custom_spec["equipment"] = {"armor": "plate-armor", "shield": False, "weapons": ["greatsword", "longbow"]}
        custom_spec["weapon_mastery_weapons"] = ["greatsword", "longbow"]
        custom_spec["ability_method"] = "standard_array"
        custom_spec["base_abilities"] = {"str": 15, "dex": 14, "con": 13, "int": 8, "wis": 12, "cha": 10}
        cval_code, cval = self.live.api("POST", "/api/builder/validate-pc", {"spec": custom_spec})
        self.assertEqual(cval_code, 200)
        self.assertTrue(cval["valid"], cval["errors"])
        self.assertEqual(cval["statblock_summary"]["ac"], 18)

        mon_code, mon = self.live.api("GET", "/api/builder/monsters?limit=25&offset=0")
        self.assertEqual(mon_code, 200)
        self.assertEqual(mon["total"], 341)
        self.assertEqual(len(mon["items"]), 25)
        self.assertEqual(self.live.api("GET", "/api/builder/monsters?bogus=1")[0], 400)

        spec = build_pc_preset("fighter", 5, self.rules)
        val_code, val = self.live.api("POST", "/api/builder/validate-pc", {"spec": spec})
        self.assertEqual(val_code, 200)
        self.assertTrue(val["valid"])
        self.assertGreater(val["statblock_summary"]["hp_max"], 0)

        bad_lvl = dict(spec, level=11)
        val_code2, val2 = self.live.api("POST", "/api/builder/validate-pc", {"spec": bad_lvl})
        self.assertEqual(val_code2, 200)
        self.assertFalse(val2["valid"])

        b_code, b_res = self.live.api("POST", "/api/builder/budget", {"party_levels": [5, 5], "monsters": ["ghoul", "skeleton"]})
        self.assertEqual(b_code, 200)
        self.assertEqual(b_res["combatant_count"], 4)

        # Cap & driver allowlist rejections on /api/builder/launch.
        base_launch = {
            "mode": "encounter",
            "name": "Test Skirmish",
            "party": [{"id": "pc-1", "spec": build_pc_preset("fighter", 1, self.rules)}],
            "rooms": [{"name": "Hall", "map_preset": "open-hall", "width_ft": 40, "height_ft": 30, "enemies": [{"monster": "goblin-warrior", "count": 1}]}],
            "play_as": "party",
            "party_agent": "heuristic-tactical",
            "enemy_agent": "heuristic-tactical",
            "seed": 42,
            "allow_short_rest": True,
        }
        # Disallow LLM driver from browser.
        bad_drv = {**base_launch, "enemy_agent": "openai-compat:gpt-4o"}
        self.assertEqual(self.live.api("POST", "/api/builder/launch", bad_drv)[0], 422)
        # Disallow > 6 PCs.
        too_many_pcs = {
            **base_launch,
            "party": [{"id": f"pc-{i}", "spec": build_pc_preset("fighter", 1, self.rules)} for i in range(7)],
        }
        self.assertEqual(self.live.api("POST", "/api/builder/launch", too_many_pcs)[0], 422)
        # Disallow > 12 enemies.
        too_many_enemies = {
            **base_launch,
            "rooms": [{**base_launch["rooms"][0], "enemies": [{"monster": "goblin-warrior", "count": 13}]}],
        }
        self.assertEqual(self.live.api("POST", "/api/builder/launch", too_many_enemies)[0], 422)
        # Disallow unknown top-level key -> 400.
        self.assertEqual(self.live.api("POST", "/api/builder/launch", {**base_launch, "api_base": "http://evil"})[0], 400)

    def test_end_to_end_single_encounter_launch_and_play(self) -> None:
        payload = {
            "mode": "encounter",
            "name": "Pillared Test",
            "party": [
                {"id": "pc-aldric", "spec": build_pc_preset("fighter", 5, self.rules)},
                {"id": "pc-dorian", "spec": build_pc_preset("cleric-life", 5, self.rules)},
            ],
            "rooms": [
                {
                    "name": "Crypt",
                    "map_preset": "pillared-crypt",
                    "width_ft": 50,
                    "height_ft": 35,
                    "enemies": [{"monster": "ghoul", "count": 2}],
                }
            ],
            "play_as": "party",
            "party_agent": "heuristic-tactical",
            "enemy_agent": "heuristic-tactical",
            "seed": 42,
            "allow_short_rest": True,
        }
        code, data = self.live.api("POST", "/api/builder/launch", payload)
        self.assertEqual(code, 200, data)
        self.assertTrue(data["ok"])
        state = data["state"]
        self.assertEqual(state["status"], "awaiting_input")
        self.assertEqual(state["scenario"]["name"], "Pillared Test")
        self.assertIn("class_resources", state["view"]["self"])
        self.assertIn("hit_dice", state["view"]["self"])
        # Take one action (end_turn) cleanly.
        act_code, act_data = self.live.api("POST", "/api/action", {"kind": "end_turn", "decision": state["decision"]})
        self.assertEqual(act_code, 200, act_data)

    def test_end_to_end_three_room_dungeon_launch_short_rest_and_finish(self) -> None:
        # Built-in dungeons must be listed in /api/builder/catalog.
        cat_code, cat = self.live.api("GET", "/api/builder/catalog")
        self.assertEqual(cat_code, 200, cat)
        dungeon_ids = [d["id"] for d in cat["dungeons"]]
        self.assertIn("ashfall-keep", dungeon_ids)

        # Launch a 3-room dungeon with 2 L5 PCs (one human-controlled, one heuristic ally) vs 1 Goblin per room.
        room = {
            "name": "Chamber",
            "map_preset": "open-hall",
            "width_ft": 35,
            "height_ft": 25,
            "enemies": [{"monster": "goblin-warrior", "count": 1}],
        }
        payload = {
            "mode": "dungeon",
            "name": "Three Room Gauntlet",
            "party": [
                {"id": "pc-aldric", "spec": build_pc_preset("fighter", 5, self.rules)},
                {"id": "pc-lyra", "spec": build_pc_preset("wizard-evoker", 5, self.rules)},
            ],
            "rooms": [
                {**room, "id": "room-1", "name": "Entry Hall"},
                {**room, "id": "room-2", "name": "Guardroom"},
                {**room, "id": "room-3", "name": "Vault"},
            ],
            "play_as": "pc-aldric",
            "party_agent": "heuristic-tactical",
            "enemy_agent": "heuristic-tactical",
            "seed": 42,
            "allow_short_rest": True,
        }
        code, data = self.live.api("POST", "/api/builder/launch", payload)
        self.assertEqual(code, 200, data)
        self.assertTrue(data["ok"])
        state = data["state"]
        self.assertNotEqual(state["status"], "error", state)

        short_rests_taken = 0
        steps = 0
        while state["status"] not in ("finished", "error", "paused") and steps < 250:
            steps += 1
            if state["status"] == "running":
                _, state = self.live.api("GET", "/api/state")
                continue
            if state["status"] == "short_rest":
                self.assertIsNotNone(state.get("dungeon_progress"))
                rc, rdata = self.live.api("POST", "/api/short-rest", {"take_rest": True, "plan": None})
                self.assertEqual(rc, 200, rdata)
                self.assertTrue(rdata["ok"])
                self.assertIsNotNone(rdata["rest"])
                self.assertTrue(rdata["rest"]["taken"])
                short_rests_taken += 1
                state = rdata["state"]
                continue
            if state["status"] == "awaiting_input":
                # Pick first attack/spell if available, else end_turn (pc-lyra heuristic also helps clear fast).
                menu = state.get("menu") or []
                attack_item = next((m for m in menu if m.get("category") in ("attack", "spell")), None)
                if attack_item is not None:
                    ac, adata = self.live.api(
                        "POST",
                        "/api/action",
                        {"kind": "menu", "index": attack_item["index"], "decision": state["decision"]},
                    )
                else:
                    ac, adata = self.live.api(
                        "POST",
                        "/api/action",
                        {"kind": "end_turn", "decision": state["decision"]},
                    )
                self.assertEqual(ac, 200, adata)
                state = adata["state"]
                continue

        self.assertEqual(state["status"], "finished", state)
        self.assertEqual(short_rests_taken, 2)

        tcode, trace = self.live.api("GET", "/api/trace")
        self.assertEqual(tcode, 200)
        self.assertEqual(trace["schema_version"], "5")
        self.assertEqual(trace["kind"], "dungeon_trace")
        self.assertEqual(trace["winner"], "party")
        self.assertEqual(trace["rooms_cleared"], 3)
        self.assertEqual(len(trace["rooms"]), 3)
        self.assertEqual(len(trace["rests"]), 2)
        self.assertTrue(all(r["taken"] for r in trace["rests"]))
        self.assertIn("scorecard", trace)
        self.assertIn("digest", trace)

    def test_client_view_exposes_class_resources_and_hit_dice_safely(self) -> None:
        obs = {
            "round": 1,
            "scenario": {"id": "x", "name": "X"},
            "self": {
                "id": "pc-1",
                "name": "Aldric",
                "side": "party",
                "kind": "pc",
                "position": {"x": 0, "y": 0},
                "hp": 44,
                "hp_max": 44,
                "ac": 19,
                "speed_ft": 30,
                "movement_remaining_ft": 30,
                "turn_resources": {"action": True, "surge_action": True, "bonus_action": True, "reaction": True},
                "class_resources": {"second_wind": {"remaining": 2, "max": 3, "recharge": "short_rest_one"}},
                "hit_dice": {"die": 10, "max": 5, "remaining": 5},
            },
            "allies": [],
            "enemies": [],
            "legal_actions": {},
        }
        view = client_view(obs)
        self.assertEqual(view["self"]["class_resources"]["second_wind"]["remaining"], 2)
        self.assertEqual(view["self"]["hit_dice"]["die"], 10)
        self.assertTrue(view["self"]["resources"]["surge_action"])

    def _sample_encounter_payload(self, *, level: int = 1, name: str = "Crypt Patrol") -> dict[str, Any]:
        return {
            "mode": "encounter",
            "name": name,
            "party": [
                {"id": "pc-aldric", "spec": build_pc_preset("fighter", level, self.rules)},
                {"id": "pc-lyra", "spec": build_pc_preset("wizard-evoker", level, self.rules)},
            ],
            "rooms": [
                {
                    "id": "room-1",
                    "name": "Entry Crypt",
                    "map_preset": "pillared-crypt",
                    "width_ft": 50,
                    "height_ft": 35,
                    "max_rounds": 12,
                    "enemies": [{"monster": "goblin-warrior", "count": 2}],
                }
            ],
            "play_as": "pc-aldric",
            "party_agent": "heuristic-tactical",
            "enemy_agent": "heuristic-tactical",
            "seed": 77,
            "allow_short_rest": True,
        }

    def _sample_dungeon_payload(self, *, level: int = 5, name: str = "Iron Vaults") -> dict[str, Any]:
        return {
            "mode": "dungeon",
            "name": name,
            "party": [
                {"id": "pc-aldric", "spec": build_pc_preset("fighter", level, self.rules)},
                {"id": "pc-lyra", "spec": build_pc_preset("wizard-evoker", level, self.rules)},
            ],
            "rooms": [
                {
                    "id": "room-1",
                    "name": "Gate",
                    "map_preset": "open-hall",
                    "width_ft": 35,
                    "height_ft": 25,
                    "enemies": [{"monster": "goblin-warrior", "count": 1}],
                },
                {
                    "id": "room-2",
                    "name": "Pillared Hall",
                    "map_preset": "pillared-crypt",
                    "width_ft": 40,
                    "height_ft": 30,
                    "enemies": [{"monster": "skeleton", "count": 1}],
                },
                {
                    "id": "room-3",
                    "name": "Bridge",
                    "map_preset": "chokepoint-bridge",
                    "width_ft": 45,
                    "height_ft": 30,
                    "enemies": [{"monster": "goblin-warrior", "count": 1}],
                },
            ],
            "play_as": "pc-aldric",
            "party_agent": "heuristic-tactical",
            "enemy_agent": "heuristic-tactical",
            "seed": 99,
            "allow_short_rest": True,
        }

    def test_builder_export_and_import_scenario_and_dungeon_roundtrip(self) -> None:
        # GET /api/builder/export before any launch returns 409.
        self.assertEqual(self.live.api("GET", "/api/builder/export")[0], 409)
        self.assertEqual(self.live.api("POST", "/api/builder/edit", {})[0], 409)

        # POST /api/builder/export compiles a runnable ScenarioSpec JSON.
        enc_payload = self._sample_encounter_payload(level=3, name="Goblin Gate")
        status, hdrs, raw = self.live.raw(
            "POST",
            "/api/builder/export",
            body=json.dumps(enc_payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.live.token}",
                "Origin": self.live.origin,
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(status, 200, raw)
        self.assertIn('filename="goblin-gate.scenario.json"', hdrs["content-disposition"])
        exported_scenario = json.loads(raw.decode("utf-8"))
        compiled_scen = load_scenario(exported_scenario, self.rules)
        self.assertEqual(compiled_scen["name"], "Goblin Gate")
        self.assertEqual(len(compiled_scen["party_ids"]), 2)
        self.assertEqual(len(compiled_scen["enemy_ids"]), 2)

        # Import that compiled ScenarioSpec JSON back into the builder.
        imp_code, imp_data = self.live.api("POST", "/api/builder/import", exported_scenario)
        self.assertEqual(imp_code, 200, imp_data)
        self.assertTrue(imp_data["ok"])
        self.assertEqual(imp_data["kind"], "scenario")
        bstate = imp_data["builder_state"]
        self.assertEqual(bstate["mode"], "encounter")
        self.assertEqual(bstate["name"], "Goblin Gate")
        self.assertEqual(len(bstate["party"]), 2)
        self.assertEqual(bstate["party"][0]["archetype"], "fighter")
        self.assertEqual(bstate["party"][0]["spec"]["level"], 3)
        self.assertTrue(bstate["party"][0]["validation"]["valid"])
        self.assertEqual(bstate["rooms"][0]["enemies"][0]["monster"], "goblin-warrior")
        self.assertEqual(bstate["rooms"][0]["enemies"][0]["count"], 2)
        self.assertEqual(bstate["rooms"][0]["bounds"], exported_scenario["bounds"])
        self.assertEqual(bstate["rooms"][0]["terrain"], exported_scenario["terrain"])

        # POST /api/builder/export compiles a runnable 3-room DungeonSpec JSON.
        dung_payload = self._sample_dungeon_payload(level=5, name="Iron Vaults")
        status2, hdrs2, raw2 = self.live.raw(
            "POST",
            "/api/builder/export",
            body=json.dumps(dung_payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.live.token}",
                "Origin": self.live.origin,
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(status2, 200, raw2)
        self.assertIn('filename="iron-vaults.dungeon.json"', hdrs2["content-disposition"])
        exported_dungeon = json.loads(raw2.decode("utf-8"))
        compiled_dung = load_dungeon(exported_dungeon, self.rules)
        self.assertEqual(compiled_dung["name"], "Iron Vaults")
        self.assertEqual(len(compiled_dung["rooms"]), 3)

        # Import both the exported custom dungeon and the built-in Ashfall Keep dungeon.
        for label, src_dungeon in (("custom", exported_dungeon), ("ashfall", _BUILTIN_DUNGEONS["ashfall-keep"])):
            ic, idata = self.live.api("POST", "/api/builder/import", src_dungeon)
            self.assertEqual(ic, 200, f"{label}: {idata}")
            self.assertEqual(idata["kind"], "dungeon")
            self.assertEqual(len(idata["builder_state"]["rooms"]), 3)
            self.assertEqual(len(idata["builder_state"]["party"]), len(src_dungeon["party"]))

        # Import native builder payload directly.
        ic_b, idata_b = self.live.api("POST", "/api/builder/import", dung_payload)
        self.assertEqual(ic_b, 200, idata_b)
        self.assertEqual(idata_b["kind"], "builder")
        self.assertEqual(idata_b["builder_state"]["seed"], 99)

    def test_builder_import_enforces_security_and_caps(self) -> None:
        base_scen = {
            "id": "cap-test",
            "name": "Cap Test",
            "bounds": {"min_x": 0, "min_y": 0, "max_x": 115, "max_y": 115},
            "terrain": {"walls": [], "difficult_terrain": [], "cover": []},
            "party": [{"id": "pc-1", "spec": build_pc_preset("fighter", 1, self.rules)}],
            "enemies": [{"id": "e-1", "monster": "goblin-warrior"}],
        }
        # > 6 PCs -> 422.
        too_many_pcs = {
            **base_scen,
            "party": [{"id": f"pc-{i}", "spec": build_pc_preset("fighter", 1, self.rules)} for i in range(7)],
        }
        self.assertEqual(self.live.api("POST", "/api/builder/import", too_many_pcs)[0], 422)
        # > 12 enemies -> 422.
        too_many_enemies = {
            **base_scen,
            "enemies": [{"id": f"e-{i}", "monster": "goblin-warrior"} for i in range(13)],
        }
        self.assertEqual(self.live.api("POST", "/api/builder/import", too_many_enemies)[0], 422)
        # > MAX_WALLS -> 422.
        too_many_walls = {
            **base_scen,
            "terrain": {
                "walls": [[(i % 20) * 5, (i // 20) * 5] for i in range(MAX_WALLS + 1)],
                "difficult_terrain": [],
                "cover": [],
            },
        }
        self.assertEqual(self.live.api("POST", "/api/builder/import", too_many_walls)[0], 422)
        # Unknown monster -> 422.
        bad_mon = {**base_scen, "enemies": [{"id": "e-1", "monster": "not-a-real-monster"}]}
        self.assertEqual(self.live.api("POST", "/api/builder/import", bad_mon)[0], 422)
        # > 3 dungeon rooms -> 422.
        room = {
            "id": "r",
            "bounds": {"min_x": 0, "min_y": 0, "max_x": 35, "max_y": 25},
            "enemies": [{"id": "e-1", "monster": "goblin-warrior"}],
        }
        too_many_rooms = {
            "id": "too-big",
            "name": "Too Big",
            "party": base_scen["party"],
            "rooms": [room, room, room, room],
        }
        self.assertEqual(self.live.api("POST", "/api/builder/import", too_many_rooms)[0], 422)
        # Disallowed LLM driver in builder payload -> 422.
        bad_drv = {**self._sample_encounter_payload(), "party_agent": "openai:gpt-4o"}
        self.assertEqual(self.live.api("POST", "/api/builder/import", bad_drv)[0], 422)
        # Unrecognized object -> 400.
        self.assertEqual(self.live.api("POST", "/api/builder/import", {"hello": "world"})[0], 400)
        # Deeply nested (~500) JSON -> clean 400 instead of RecursionError / 500 (#152 N1).
        deep_raw = (b'{"a":' * 500) + b"{}" + (b"}" * 500)
        deep_status, _, deep_body = self.live.raw(
            "POST",
            "/api/builder/import",
            body=deep_raw,
            headers={
                "Authorization": f"Bearer {self.live.token}",
                "Origin": self.live.origin,
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(deep_status, 400, deep_body)
        # Direct import_builder_json depth cap raises KeyError cleanly (no RecursionError).
        nested: dict[str, Any] = {}
        cur = nested
        for _ in range(40):
            nxt: dict[str, Any] = {}
            cur["a"] = nxt
            cur = nxt
        with self.assertRaises(KeyError):
            import_builder_json(nested, self.rules)
        # Auth required on new endpoints.
        self.assertEqual(self.live.raw("GET", "/api/builder/state")[0], 401)
        self.assertEqual(self.live.raw("GET", "/api/builder/export")[0], 401)
        # Helper direct call sanity.
        res = import_builder_json(base_scen, self.rules)
        self.assertEqual(res["kind"], "scenario")

    def test_edit_and_rerun_after_pause_and_finish_plus_save_build(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            build_path = Path(tmp) / "custom-build.json"
            # CLI flag parsing, overwrite protection, and path-collision guard.
            cfg = config_from_args(build_parser().parse_args(["--builder", "--save-build", str(build_path)]))
            self.assertTrue(cfg.builder_mode)
            self.assertEqual(cfg.save_build, build_path)
            with self.assertRaises(ValueError):
                config_from_args(
                    build_parser().parse_args(
                        ["--builder", "--out-trace", str(build_path), "--save-build", str(build_path)]
                    )
                )

            live = _LiveBuilder(TabletopConfig(builder_mode=True, save_build=build_path), self.rules)
            try:
                # Initially no draft stored.
                sc, sdata = live.api("GET", "/api/builder/state")
                self.assertEqual(sc, 200)
                self.assertFalse(sdata["has_draft"])
                self.assertIsNone(sdata["builder_state"])

                # Launch L1 encounter -> build JSON is saved immediately on launch.
                payload_l1 = self._sample_encounter_payload(level=1, name="Level Bump Test")
                lc, ldata = live.api("POST", "/api/builder/launch", payload_l1)
                self.assertEqual(lc, 200, ldata)
                st = ldata["state"]
                self.assertEqual(st["status"], "awaiting_input")
                self.assertTrue(st["build_written"])
                self.assertTrue(build_path.is_file())
                saved_l1 = json.loads(build_path.read_text(encoding="utf-8"))
                self.assertEqual(saved_l1["party_level"], 1)
                self.assertEqual(load_scenario(saved_l1, self.rules)["name"], "Level Bump Test")

                # Cannot overwrite existing --save-build without --force on a fresh CLI launch.
                with self.assertRaises(FileExistsError):
                    config_from_args(build_parser().parse_args(["--builder", "--save-build", str(build_path)]))
                cfg_force = config_from_args(
                    build_parser().parse_args(["--builder", "--save-build", str(build_path), "--force"])
                )
                self.assertTrue(cfg_force.force)

                # GET /api/builder/export returns the active compiled build even mid-run.
                ec, edata = live.api("GET", "/api/builder/export")
                self.assertEqual(ec, 200)
                self.assertEqual(edata["name"], "Level Bump Test")

                # Cannot return to Builder while awaiting_input.
                self.assertEqual(live.api("POST", "/api/builder/edit", {})[0], 409)

                # Quit (pause) -> features.edit_builder becomes True.
                qc, qdata = live.api("POST", "/api/quit", {"decision": st["decision"]})
                self.assertEqual(qc, 200, qdata)
                self.assertEqual(qdata["state"]["status"], "paused")
                self.assertTrue(qdata["state"]["features"]["edit_builder"])

                # Edit & Rerun returns cleanly to status="builder" with exact pre-populated payload.
                edc, eddata = live.api("POST", "/api/builder/edit", {})
                self.assertEqual(edc, 200, eddata)
                self.assertEqual(eddata["state"]["status"], "builder")
                draft = eddata["builder_state"]
                self.assertEqual(draft["name"], "Level Bump Test")
                self.assertEqual(draft["seed"], 77)
                self.assertEqual(draft["party"][0]["spec"]["level"], 1)
                self.assertEqual(draft["rooms"][0]["map_preset"], "pillared-crypt")
                self.assertEqual(draft["rooms"][0]["enemies"][0]["count"], 2)

                # GET /api/builder/state returns the same draft (for page reloads without localStorage).
                sc2, sdata2 = live.api("GET", "/api/builder/state")
                self.assertEqual(sc2, 200)
                self.assertTrue(sdata2["has_draft"])
                self.assertEqual(sdata2["builder_state"]["name"], "Level Bump Test")

                # Bump party from L1 to L3 and re-launch; --save-build updates cleanly in place.
                payload_l3 = self._sample_encounter_payload(level=3, name="Level Bump Test")
                lc3, ldata3 = live.api("POST", "/api/builder/launch", payload_l3)
                self.assertEqual(lc3, 200, ldata3)
                self.assertEqual(ldata3["state"]["status"], "awaiting_input")
                saved_l3 = json.loads(build_path.read_text(encoding="utf-8"))
                self.assertEqual(saved_l3["party_level"], 3)

                # Play through to finished -> features.edit_builder is True -> Edit & Rerun works after finish too.
                st3 = ldata3["state"]
                steps = 0
                while st3["status"] not in ("finished", "error", "paused") and steps < 120:
                    steps += 1
                    if st3["status"] == "running":
                        _, st3 = live.api("GET", "/api/state")
                        continue
                    menu = st3.get("menu") or []
                    act = next((m for m in menu if m.get("category") in ("attack", "spell")), None)
                    body = (
                        {"kind": "menu", "index": act["index"], "decision": st3["decision"]}
                        if act is not None
                        else {"kind": "end_turn", "decision": st3["decision"]}
                    )
                    ac, adata = live.api("POST", "/api/action", body)
                    self.assertEqual(ac, 200, adata)
                    st3 = adata["state"]
                self.assertEqual(st3["status"], "finished", st3)
                self.assertTrue(st3["features"]["edit_builder"])

                edc2, eddata2 = live.api("POST", "/api/builder/edit", {})
                self.assertEqual(edc2, 200, eddata2)
                self.assertEqual(eddata2["state"]["status"], "builder")
                self.assertEqual(eddata2["builder_state"]["party"][0]["spec"]["level"], 3)
            finally:
                live.close()

    def test_non_builder_session_disables_edit_builder(self) -> None:
        live = _LiveBuilder(TabletopConfig(scenario="goblin-ambush", play_as="pc-bram"), self.rules)
        try:
            _, st = live.api("POST", "/api/start", {})
            self.assertFalse(st["state"]["features"]["edit_builder"])
            _, q = live.api("POST", "/api/quit", {"decision": st["state"]["decision"]})
            self.assertEqual(q["state"]["status"], "paused")
            self.assertFalse(q["state"]["features"]["edit_builder"])
            self.assertEqual(live.api("POST", "/api/builder/edit", {})[0], 409)
        finally:
            live.close()


if __name__ == "__main__":
    unittest.main()
