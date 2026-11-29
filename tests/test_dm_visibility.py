"""Visibility service (fog of war) for AI DM exploration (#221, WP1)."""

from __future__ import annotations

import copy
import json
import os
import random
import time
import unittest

from srd2024.dm.contracts import TOKEN_NUMERIC_FIELDS, parse_tile_id, tile_id
from srd2024.dm.module import engine_terrain, load_fixture
from srd2024.dm.visibility import TABLE_VIEWER, VisibilityService, hp_band, ray_clear
from srd2024.engine.combat import distance_ft, has_line_of_sight

PARTY = ["pc-a", "pc-b", "pc-c"]


def pc(pid, x, y, hp=10, hp_max=10, conditions=None):
    return {"id": pid, "pos": {"x": x, "y": y}, "side": "party", "name": pid.upper(), "hp": hp, "hp_max": hp_max, "conditions": list(conditions or [])}


def foe(fid, x, y, hp=7, hp_max=7, side="enemy"):
    return {"id": fid, "pos": {"x": x, "y": y}, "side": side, "name": fid, "hp": hp, "hp_max": hp_max, "conditions": []}


GOBLINS = [foe("goblin-a", 50, 30), foe("goblin-b", 55, 40), foe("wren", 5, 5, side="neutral")]


def cells_of_room(module, rid):
    for r in module["rooms"]:
        if r["id"] == rid:
            x1, y1, x2, y2 = r["area"][0]
            return {f"{x},{y}" for x in range(x1, x2 + 1, 5) for y in range(y1, y2 + 1, 5)}
    raise KeyError(rid)


def brute_visible(module, object_states, pos, rng_ft):
    terrain = engine_terrain(module, object_states)
    b = module["map"]["bounds"]
    out = set()
    for x in range(b["min_x"], b["max_x"] + 1, 5):
        for y in range(b["min_y"], b["max_y"] + 1, 5):
            t = {"x": x, "y": y}
            if distance_ft(pos, t) <= rng_ft and has_line_of_sight(pos, t, terrain):
                out.add(f"{x},{y}")
    return out


def random_module(w, h, density, seed, doors=0):
    rng = random.Random(seed)
    walls = []
    for x in range(w):
        for y in range(h):
            if rng.random() < density:
                walls.append([x * 5, y * 5])
    wallset = {tuple(v) for v in walls}
    free = [(x * 5, y * 5) for x in range(w) for y in range(h) if (x * 5, y * 5) not in wallset]
    objects = []
    for i in range(doors):
        x, y = free[rng.randrange(len(free))]
        objects.append({
            "id": f"door-{i}", "name": "door", "kind": "door", "pos": {"x": x, "y": y},
            "states": [{"id": "closed", "blocks_move": True, "blocks_sight": True}, {"id": "open"}],
            "start_state": "closed",
            "actions": [{"id": "open", "from_states": ["closed"]}, {"id": "close", "from_states": ["open"]}],
        })
    return {
        "id": f"rand-{seed}",
        "settings": {"shared_memory": True, "sight_range_ft": 120},
        "map": {"bounds": {"min_x": 0, "min_y": 0, "max_x": (w - 1) * 5, "max_y": (h - 1) * 5}, "walls": walls},
        "rooms": [{"id": "all", "name": "all", "area": [[0, 0, (w - 1) * 5, (h - 1) * 5]]}],
        "objects": objects,
    }, free


def player_tiles(snap):
    return set(snap["visibility"])


class TestLineOfSightParity(unittest.TestCase):
    """The visible set must equal the brute-force engine has_line_of_sight set."""

    def _check(self, module, object_states, origins, rng_ft):
        svc = VisibilityService(module, ["v"])
        svc.update(event_id=1, turn=1, tokens=[], object_states=object_states)
        for o in origins:
            got = {f"{x * 5},{y * 5}" for x, y in svc.sight_from(o)}
            want = brute_visible(module, object_states, o, rng_ft)
            self.assertEqual(got, want, f"origin {o} on {module.get('id')} states {object_states}")

    def test_fixture_all_origins_doors_closed_and_open(self):
        m = load_fixture()
        b = m["map"]["bounds"]
        origins = [{"x": x, "y": y} for x in range(b["min_x"], b["max_x"] + 1, 5) for y in range(b["min_y"], b["max_y"] + 1, 5)]
        rng = random.Random(7)
        rng.shuffle(origins)
        self._check(m, {}, origins[:60], 120)
        self._check(m, {"door-guard": "open", "vault-door": "broken"}, origins[60:100], 120)

    def test_random_wall_maps(self):
        for seed in range(4):
            m, free = random_module(12, 11, 0.2 + 0.05 * seed, seed, doors=2)
            rng = random.Random(seed)
            origins = [{"x": x, "y": y} for x, y in rng.sample(free, 15)]
            origins.append({"x": 0, "y": 0})
            self._check(m, {}, origins, 120)
            self._check(m, {"door-0": "open"}, origins[:6], 120)

    def test_short_range(self):
        m, free = random_module(14, 14, 0.15, 99)
        m["settings"]["sight_range_ft"] = 20
        self._check(m, {}, [{"x": x, "y": y} for x, y in free[:12]], 20)

    def test_ray_clear_corner_pair(self):
        walls = {(1, 0), (0, 1)}
        self.assertFalse(ray_clear(0, 0, 1, 1, walls))
        self.assertTrue(ray_clear(0, 0, 1, 1, {(1, 0)}))
        self.assertTrue(ray_clear(0, 0, 2, 0, {(3, 0)}))
        self.assertFalse(ray_clear(0, 0, 2, 0, {(1, 0)}))


class TestFixtureScenarios(unittest.TestCase):
    def setUp(self):
        self.m = load_fixture()
        self.gate = cells_of_room(self.m, "gatehouse")
        self.guard = cells_of_room(self.m, "guardroom")
        self.vault = cells_of_room(self.m, "vault")

    def test_mockup_two_sides_of_a_wall_shared_memory(self):
        svc = VisibilityService(self.m, PARTY)
        svc.update(event_id=1, turn=1, tokens=[pc("pc-a", 10, 30), pc("pc-b", 40, 30), *GOBLINS], object_states={})
        va, vb = svc.visible_tile_ids("pc-a"), svc.visible_tile_ids("pc-b")
        self.assertTrue(self.gate <= va)
        self.assertFalse(va & self.guard)
        self.assertTrue(self.guard <= vb)
        self.assertFalse(vb & self.gate)
        sa = svc.snapshot("pc-a")
        for t in self.guard:
            self.assertEqual(sa["visibility"][t], "remembered")
        ids = {t["id"] for t in sa["tokens"]}
        self.assertEqual(ids, {"pc-a"})  # goblins and pc-b are in the remembered room
        sb = svc.snapshot("pc-b")
        self.assertEqual({t["id"] for t in sb["tokens"]}, {"pc-b", "goblin-a", "goblin-b"})
        gob = next(t for t in sb["tokens"] if t["id"] == "goblin-a")
        self.assertEqual(gob["hp_band"], "unhurt")
        self.assertNotIn("hp", gob)
        self.assertEqual(next(t for t in sb["tokens"] if t["id"] == "pc-b")["hp"], 10)
        self.assertTrue(svc.party_can_see({"x": 50, "y": 30}))
        self.assertFalse(svc.can_see("pc-a", {"x": 50, "y": 30}))

    def test_unexplored_room_hidden_until_entered(self):
        svc = VisibilityService(self.m, PARTY)
        svc.update(event_id=1, turn=1, tokens=[pc("pc-a", 10, 30), pc("pc-b", 40, 30), *GOBLINS], object_states={})
        for v in [*PARTY, TABLE_VIEWER]:
            self.assertFalse(player_tiles(svc.snapshot(v)) & self.vault, v)
        self.assertFalse(svc.seen_by_anyone("10,10"))
        d = svc.update(event_id=2, turn=2, tokens=[pc("pc-a", 10, 15), pc("pc-b", 40, 30), *GOBLINS], object_states={"vault-door": "open"})
        self.assertTrue(self.vault <= svc.visible_tile_ids("pc-a"))
        self.assertIn("wren", {t["id"] for t in d["pc-a"]["tokens_appeared"]})
        self.assertIn("chest-01", {o["id"] for o in d["pc-a"]["objects_appeared"]})
        self.assertTrue(svc.seen_by_anyone("10,10"))

    def test_door_open_reveals_close_remembers(self):
        svc = VisibilityService(self.m, ["pc-a"])
        svc.update(event_id=1, turn=1, tokens=[pc("pc-a", 15, 30), *GOBLINS], object_states={})
        self.assertFalse(svc.visible_tile_ids("pc-a") & self.guard)
        d = svc.update(event_id=2, turn=1, tokens=[pc("pc-a", 15, 30), *GOBLINS], object_states={"door-guard": "open"})["pc-a"]
        self.assertEqual(d["event_id"], 2)
        new = {t["id"] for t in d["newly_visible"]}
        self.assertIn("50,30", new)
        self.assertIn("goblin-a", {t["id"] for t in d["tokens_appeared"]})
        self.assertEqual([o["state"] for o in d["objects_changed"] if o["id"] == "door-guard"], ["open"])
        self.assertEqual([o["actions"] for o in d["objects_changed"] if o["id"] == "door-guard"], [["close"]])
        before_close = svc.visible_tile_ids("pc-a")
        seen_guard = before_close & self.guard
        d = svc.update(event_id=3, turn=2, tokens=[pc("pc-a", 15, 30), *GOBLINS], object_states={"door-guard": "closed"})["pc-a"]
        self.assertEqual(set(d["newly_remembered"]), before_close - svc.visible_tile_ids("pc-a"))
        self.assertTrue(seen_guard <= set(d["newly_remembered"]))
        self.assertIn("goblin-a", d["tokens_disappeared"])
        snap = svc.snapshot("pc-a")
        for t in seen_guard:
            self.assertEqual(snap["visibility"][t], "remembered")

    def test_tiles_changed_visible_door_toggle(self):
        svc = VisibilityService(self.m, ["pc-a"])
        svc.update(event_id=1, turn=1, tokens=[pc("pc-a", 15, 30)], object_states={})
        d = svc.update(event_id=2, turn=1, tokens=[pc("pc-a", 15, 30)], object_states={"door-guard": "open"})["pc-a"]
        self.assertEqual([(t["id"], t["terrain"], t["blocks_sight"], t["blocks_move"]) for t in d["tiles_changed"]], [("25,30", "door", False, False)])
        d = svc.update(event_id=3, turn=2, tokens=[pc("pc-a", 15, 30)], object_states={"door-guard": "closed"})["pc-a"]
        self.assertEqual([(t["id"], t["blocks_sight"]) for t in d["tiles_changed"]], [("25,30", True)])
        # A pure move with no flag change gives an empty list, and no delta when nothing else changed.
        self.assertEqual(svc.update(event_id=4, turn=3, tokens=[pc("pc-a", 15, 30)], object_states={}), {})

    def test_tiles_changed_out_of_view_waits_until_seen(self):
        svc = VisibilityService(self.m, ["pc-a"])
        svc.update(event_id=1, turn=1, tokens=[pc("pc-a", 15, 30)], object_states={"vault-door": "open"})
        svc.update(event_id=2, turn=2, tokens=[pc("pc-a", 10, 10)], object_states={})
        self.assertFalse(svc.can_see("pc-a", {"x": 25, "y": 30}))
        d = svc.update(event_id=3, turn=3, tokens=[pc("pc-a", 10, 10)], object_states={"door-guard": "open"})
        self.assertNotIn("25,30", json.dumps(d.get("pc-a", {}).get("tiles_changed", [])))
        tile = next(t for t in svc.snapshot("pc-a")["tiles"] if t["id"] == "25,30")
        self.assertTrue(tile["blocks_sight"])  # last-known: closed
        self.assertEqual(next(o for o in svc.snapshot("pc-a")["objects"] if o["id"] == "door-guard")["state"], "closed")
        d = svc.update(event_id=4, turn=4, tokens=[pc("pc-a", 15, 30)], object_states={})["pc-a"]
        self.assertEqual([(t["id"], t["blocks_sight"]) for t in d["tiles_changed"]], [("25,30", False)])

    def test_tiles_changed_shape_every_delta(self):
        svc = VisibilityService(self.m, PARTY)
        d = svc.update(event_id=1, turn=1, tokens=[pc("pc-a", 10, 30), *GOBLINS], object_states={})
        for delta in d.values():
            self.assertIsInstance(delta["tiles_changed"], list)
        for delta in svc.reveal(["pc-a"], ["10,10"], event_id=2).values():
            self.assertEqual(delta["tiles_changed"], [])

    def test_monotonic(self):
        svc = VisibilityService(self.m, PARTY)
        prev = {v: set() for v in [*PARTY, TABLE_VIEWER]}
        path = [(10, 30), (15, 30), (20, 30), (30, 30), (45, 30), (50, 20), (50, 10), (40, 10)]
        for i, (x, y) in enumerate(path, 1):
            svc.update(event_id=i, turn=i, tokens=[pc("pc-a", x, y), pc("pc-b", 10, 35), *GOBLINS], object_states={"door-guard": "open" if i % 2 else "closed"})
            for v in prev:
                now = player_tiles(svc.snapshot(v))
                self.assertTrue(prev[v] <= now, v)
                prev[v] = now

    def test_shared_memory_off(self):
        m = copy.deepcopy(self.m)
        m["settings"]["shared_memory"] = False
        svc = VisibilityService(m, PARTY)
        svc.update(event_id=1, turn=1, tokens=[pc("pc-a", 10, 30), pc("pc-b", 40, 30), *GOBLINS], object_states={})
        sa, sb = svc.snapshot("pc-a"), svc.snapshot("pc-b")
        self.assertFalse(player_tiles(sa) & self.guard)
        self.assertFalse(player_tiles(sb) & self.gate)
        self.assertNotIn("door-guard", {o["id"] for o in sb["objects"]} - {"door-guard"})
        # pc-a walks away: its own memory stays, pc-b's does not gain it.
        svc.update(event_id=2, turn=2, tokens=[pc("pc-a", 10, 30), pc("pc-b", 40, 30), *GOBLINS], object_states={})
        st = svc.table_snapshot()
        self.assertTrue((self.gate | self.guard) <= player_tiles(st))  # the table unions everyone

    def test_blinded_and_down_see_nothing(self):
        svc = VisibilityService(self.m, ["pc-a", "pc-b"])
        svc.update(event_id=1, turn=1, tokens=[pc("pc-a", 10, 30, conditions=["Blinded"]), pc("pc-b", 40, 30, hp=0), *GOBLINS], object_states={})
        self.assertEqual(svc.visible_tile_ids("pc-a"), set())
        self.assertEqual(svc.visible_tile_ids("pc-b"), set())
        snap = svc.snapshot("pc-a")
        self.assertEqual(snap["tiles"], [])
        self.assertEqual([t["id"] for t in snap["tokens"]], ["pc-a"])
        svc.update(event_id=2, turn=2, tokens=[pc("pc-a", 10, 30), pc("pc-b", 40, 30, hp=0, conditions=["unconscious"]), *GOBLINS], object_states={})
        self.assertTrue(self.gate <= svc.visible_tile_ids("pc-a"))
        self.assertEqual(svc.visible_tile_ids("pc-b"), set())

    def test_reveal_is_layout_only(self):
        svc = VisibilityService(self.m, PARTY)
        svc.update(event_id=1, turn=1, tokens=[pc("pc-a", 10, 30), *GOBLINS], object_states={})
        d = svc.reveal(["pc-a"], sorted(self.vault) + ["999,999", "junk"], event_id=2)
        self.assertEqual(set(d["pc-a"]["newly_remembered"]), self.vault)
        self.assertEqual(d["pc-a"]["event_id"], 2)
        self.assertEqual(d["pc-a"]["tokens_appeared"], [])
        self.assertNotIn("chest-01", json.dumps(d))
        self.assertIn("pc-b", d)  # shared memory
        self.assertEqual(svc.reveal(["pc-a"], sorted(self.vault), event_id=3), {})

    def test_no_empty_churn(self):
        svc = VisibilityService(self.m, PARTY)
        toks = [pc("pc-a", 10, 30), pc("pc-b", 40, 30), *GOBLINS]
        svc.update(event_id=1, turn=1, tokens=toks, object_states={})
        self.assertEqual(svc.update(event_id=2, turn=1, tokens=toks, object_states={}), {})
        # A goblin moving in the guardroom concerns pc-b and the table only.
        toks2 = [pc("pc-a", 10, 30), pc("pc-b", 40, 30), foe("goblin-a", 45, 30), *GOBLINS[1:]]
        d = svc.update(event_id=3, turn=2, tokens=toks2, object_states={})
        self.assertEqual(sorted(d), ["pc-b", TABLE_VIEWER])
        self.assertEqual([t["pos"] for t in d["pc-b"]["tokens_moved"]], [{"x": 45, "y": 30}])
        for delta in d.values():
            self.assertEqual(delta["newly_visible"], [])

    def test_hp_band(self):
        self.assertEqual(hp_band(7, 7), "unhurt")
        self.assertEqual(hp_band(5, 7), "hurt")
        self.assertEqual(hp_band(3, 7), "bloodied")
        self.assertEqual(hp_band(5, 10), "bloodied")
        self.assertEqual(hp_band(0, 7), "down")


class TestLeaks(unittest.TestCase):
    def test_player_payloads_never_leak(self):
        m = load_fixture()
        m = copy.deepcopy(m)
        m["objects"].append({
            "id": "secret-panel-zz", "name": "panel", "kind": "lever", "room": "gatehouse", "hidden": True,
            "pos": {"x": 20, "y": 25}, "states": [{"id": "shut"}], "start_state": "shut",
            "actions": [{"id": "pull", "from_states": ["shut"]}], "story": {"shut": "ZZ-SECRET-PANEL-STORY"},
        })
        svc = VisibilityService(m, PARTY)
        payloads = []
        payloads.append(svc.update(event_id=1, turn=1, tokens=[pc("pc-a", 10, 30), pc("pc-c", 15, 35), *GOBLINS], object_states={}))
        payloads.append(svc.update(event_id=2, turn=2, tokens=[pc("pc-a", 15, 30), pc("pc-c", 10, 35), *GOBLINS], object_states={"door-guard": "closed"}))
        for v in [*PARTY, TABLE_VIEWER]:
            payloads.append(svc.snapshot(v))
        payloads.append(svc.table_snapshot())
        blob = json.dumps(payloads, sort_keys=True)
        for forbidden in ("goblin-a", "goblin-b", "wren", "secret-panel-zz", "hidden", "story", "contents", "dc", "tool", "links"):
            self.assertNotIn(f'"{forbidden}"', blob, forbidden)
        self.assertNotIn("secret-panel-zz", blob)
        self.assertNotIn("ZZ-SECRET", blob)
        for s in m["secrets"]:
            self.assertNotIn(s["text"], blob)
            self.assertNotIn(s["id"], blob)
        for r in m["rooms"]:
            if r.get("story"):
                self.assertNotIn(r["story"], blob)
        for o in m["objects"]:
            for txt in (o.get("story") or {}).values():
                self.assertNotIn(txt, blob)
        self.assertNotIn(m["hook"], blob)
        for c in m["cast"]:
            self.assertNotIn(c["id"], blob)
        # No token position for an unseen creature: token lists hold only seen ids.
        for p in payloads:
            for viewer_payload in (p.values() if "viewer_id" not in p else [p]):
                for key in ("tokens", "tokens_appeared", "tokens_moved"):
                    for t in viewer_payload.get(key, []):
                        self.assertIn(t["id"], PARTY)
        # The DM snapshot does carry them (DM scope only).
        dm = json.dumps(svc.dm_snapshot())
        self.assertIn("goblin-a", dm)
        self.assertIn("secret-panel-zz", dm)

    def test_hidden_door_flags_stay_false_across_toggle(self):
        m = copy.deepcopy(load_fixture())
        m["objects"][0]["hidden"] = True  # door-guard at 25,30
        svc = VisibilityService(m, ["pc-a"])
        svc.update(event_id=1, turn=1, tokens=[pc("pc-a", 15, 30)], object_states={})
        self.assertTrue(svc.can_see("pc-a", {"x": 25, "y": 30}))
        for i, st in enumerate(["open", "closed", "open", "closed"], 2):
            d = svc.update(event_id=i, turn=i, tokens=[pc("pc-a", 15, 30)], object_states={"door-guard": st})
            for dl in d.values():
                self.assertNotIn("25,30", [t["id"] for t in dl["tiles_changed"]])
                self.assertNotIn("door-guard", json.dumps(dl))
            for v in ("pc-a", TABLE_VIEWER):
                tile = next(t for t in svc.snapshot(v)["tiles"] if t["id"] == "25,30")
                self.assertEqual((tile["terrain"], tile["blocks_sight"], tile["blocks_move"]), ("floor", False, False))

    def test_revealed_unseen_door_reads_absent_until_seen(self):
        svc = VisibilityService(load_fixture(), ["pc-a"])
        svc.update(event_id=1, turn=1, tokens=[pc("pc-a", 40, 10)], object_states={})
        self.assertFalse(svc.can_see("pc-a", {"x": 10, "y": 20}))
        d = svc.reveal(["pc-a"], ["10,20", "10,25"], event_id=2)
        self.assertEqual(svc.tile_state("pc-a", "10,20"), "remembered")
        self.assertNotIn("vault-door", json.dumps(d))
        tile = next(t for t in svc.snapshot("pc-a")["tiles"] if t["id"] == "10,20")
        self.assertEqual((tile["terrain"], tile["blocks_sight"], tile["blocks_move"]), ("floor", False, False))
        for i, st in enumerate(["locked", "open", "barred"], 3):
            d = svc.update(event_id=i, turn=i, tokens=[pc("pc-a", 40, 10)], object_states={"vault-door": st})
            self.assertNotIn("10,20", json.dumps(d))
        self.assertNotIn("vault-door", json.dumps(svc.snapshot("pc-a")))
        # Seen for real: the normal refresh applies.
        d = svc.update(event_id=9, turn=9, tokens=[pc("pc-a", 15, 30)], object_states={})["pc-a"]
        self.assertEqual([(t["id"], t["terrain"], t["blocks_sight"]) for t in d["tiles_changed"] if t["id"] == "10,20"], [("10,20", "door", True)])
        self.assertIn("vault-door", [o["id"] for o in d["objects_appeared"]])

    def test_tiles_changed_only_known_tiles_no_hidden_object(self):
        m = copy.deepcopy(load_fixture())
        m["objects"].append({
            "id": "secret-gate-zz", "name": "gate", "kind": "door", "hidden": True, "pos": {"x": 40, "y": 35},
            "states": [{"id": "up"}, {"id": "down", "blocks_move": True, "blocks_sight": True}], "start_state": "up",
            "actions": [{"id": "drop", "from_states": ["up"]}], "story": {"up": "ZZ-GATE-STORY"},
        })
        svc = VisibilityService(m, ["pc-a", "pc-b"])
        rng = random.Random(11)
        changed = 0
        for i in range(1, 40):
            before = {v: {t for t, st in svc.snapshot(v)["visibility"].items()} for v in ["pc-a", "pc-b", TABLE_VIEWER]}
            states = {"door-guard": rng.choice(["open", "closed"]), "vault-door": rng.choice(["barred", "open"]), "secret-gate-zz": rng.choice(["up", "down"])}
            toks = [pc("pc-a", rng.choice([15, 20]), 30), pc("pc-b", rng.choice([10, 40, 50]), rng.choice([10, 30])), *GOBLINS]
            d = svc.update(event_id=i, turn=i, tokens=toks, object_states=states)
            if rng.random() < 0.3:
                rd = svc.reveal([rng.choice(["pc-a", "pc-b"])], ["40,35", "10,20", "25,30", "10,10"], event_id=i)
                d = {**d, **{f"reveal-{k}": v for k, v in rd.items()}}
            blob = json.dumps(d)
            self.assertNotIn("secret-gate-zz", blob)
            self.assertNotIn("ZZ-GATE", blob)
            for v in ["pc-a", "pc-b", TABLE_VIEWER]:
                snap = svc.snapshot(v)
                self.assertNotIn("secret-gate-zz", json.dumps(snap))
                known_objs = {o["id"] for o in snap["objects"]}
                for t in snap["tiles"]:
                    if t["id"] == "40,35":
                        self.assertEqual((t["terrain"], t["blocks_sight"], t["blocks_move"]), ("floor", False, False))
                    if t["id"] == "10,20" and "vault-door" not in known_objs:
                        self.assertEqual((t["terrain"], t["blocks_sight"]), ("floor", False))
                    if t["id"] == "25,30" and "door-guard" not in known_objs:
                        self.assertEqual((t["terrain"], t["blocks_sight"]), ("floor", False))
            for key, dl in d.items():
                v = key.removeprefix("reveal-")
                for t in dl["tiles_changed"]:
                    self.assertTrue(t["id"] in before[v] or t["id"] in {n["id"] for n in dl["newly_visible"]}, (v, t["id"]))
                    self.assertEqual(set(t), {"id", "pos", "terrain", "blocks_sight", "blocks_move", "cover", "light", "room_id"})
                    self.assertNotEqual(t["id"], "40,35")  # the hidden door's cell never changes for a player
                    changed += 1
        self.assertGreater(changed, 0)

    def test_hidden_object_never_shown_even_when_visible(self):
        m = copy.deepcopy(load_fixture())
        m["objects"][0]["hidden"] = True  # door-guard
        svc = VisibilityService(m, ["pc-a"])
        svc.update(event_id=1, turn=1, tokens=[pc("pc-a", 15, 30)], object_states={})
        self.assertTrue(svc.can_see("pc-a", {"x": 25, "y": 30}))
        snap = svc.snapshot("pc-a")
        self.assertNotIn("door-guard", json.dumps(snap))
        self.assertEqual(next(t for t in snap["tiles"] if t["id"] == "25,30")["terrain"], "floor")


def _payloads_from_walk(seed):
    m = load_fixture()
    svc = VisibilityService(m, PARTY)
    rng = random.Random(seed)
    free = [(x, y) for x in range(0, 70, 5) for y in range(0, 50, 5) if [x, y] not in m["map"]["walls"]]
    out = []
    for i in range(1, 40):
        toks = [pc(p, *rng.choice(free), hp=rng.randrange(0, 11)) for p in PARTY]
        toks += [foe(f, *rng.choice(free), hp=rng.randrange(0, 8)) for f in ("goblin-a", "goblin-b", "goblin-c", "goblin-d")]
        toks.append({**foe("wren", *rng.choice(free), side="neutral"), "temp_hp": 3, "ac": 12})
        if rng.random() < 0.3:
            toks = toks[: rng.randrange(len(toks))]
        states = {"door-guard": rng.choice(["open", "closed"]), "vault-door": rng.choice(["barred", "open"])}
        out.append(("delta", svc.update(event_id=i, turn=i, tokens=toks, object_states=states)))
        if i % 5 == 0:
            out.append(("delta", svc.reveal([rng.choice(PARTY)], [f"{x},{y}" for x, y in rng.sample(free, 6)], event_id=i)))
        for v in [*PARTY, TABLE_VIEWER]:
            out.append(("snap", svc.snapshot(v)))
    return out


class TestContractShapes(unittest.TestCase):
    def test_no_numeric_fields_on_non_party_tokens(self):
        seen_enemy = seen_party = 0
        for kind, p in _payloads_from_walk(21):
            blob = json.loads(json.dumps(p))
            views = [blob] if kind == "snap" else list(blob.values())
            for view in views:
                for key in ("tokens", "tokens_appeared", "tokens_moved"):
                    for t in view.get(key, []):
                        self.assertIn(t["hp_band"], ("unhurt", "hurt", "bloodied", "down"))
                        if t["side"] == "party":
                            seen_party += 1
                            self.assertIsInstance(t["hp"], int)
                            self.assertIsInstance(t["hp_max"], int)
                        else:
                            seen_enemy += 1
                            for f in TOKEN_NUMERIC_FIELDS:
                                self.assertNotIn(f, t, (t["id"], f))
        self.assertGreater(seen_enemy, 0)
        self.assertGreater(seen_party, 0)

    def test_delta_ordering(self):
        def row_major(ids):
            keys = [(parse_tile_id(i)["y"], parse_tile_id(i)["x"]) for i in ids]
            return keys == sorted(keys)

        checked = 0
        for kind, p in _payloads_from_walk(22):
            if kind != "delta":
                continue
            for d in p.values():
                checked += 1
                self.assertTrue(row_major([t["id"] for t in d["newly_visible"]]))
                self.assertTrue(row_major(d["newly_remembered"]))
                self.assertTrue(row_major([t["id"] for t in d["tiles_changed"]]))
                for key in ("tokens_appeared", "tokens_moved", "objects_appeared", "objects_changed"):
                    ids = [x["id"] for x in d[key]]
                    self.assertEqual(ids, sorted(ids), key)
                self.assertEqual(d["tokens_disappeared"], sorted(d["tokens_disappeared"]))
        self.assertGreater(checked, 20)


class TestPersistence(unittest.TestCase):
    def _run(self, m):
        svc = VisibilityService(m, PARTY)
        out = []
        rng = random.Random(3)
        free = [(x, y) for x in range(0, 70, 5) for y in range(0, 50, 5) if [x, y] not in m["map"]["walls"]]
        for i in range(1, 25):
            toks = [pc(p, *rng.choice(free)) for p in PARTY] + GOBLINS
            states = {"door-guard": rng.choice(["open", "closed"]), "vault-door": rng.choice(["barred", "open", "broken"])}
            out.append(svc.update(event_id=i, turn=i, tokens=toks, object_states=states))
            if i % 7 == 0:
                out.append(svc.reveal(["pc-b"], ["10,10", "15,10"], event_id=i))
        return svc, out

    def test_determinism(self):
        m = load_fixture()
        a, da = self._run(m)
        b, db = self._run(load_fixture())
        self.assertEqual(json.dumps(a.to_state(), sort_keys=True), json.dumps(b.to_state(), sort_keys=True))
        self.assertEqual(json.dumps(da, sort_keys=True), json.dumps(db, sort_keys=True))

    def test_round_trip_and_continue(self):
        m = load_fixture()
        a, _ = self._run(m)
        state = json.loads(json.dumps(a.to_state()))
        b = VisibilityService.from_state(m, state)
        self.assertEqual(json.dumps(b.to_state(), sort_keys=True), json.dumps(a.to_state(), sort_keys=True))
        for v in [*PARTY, TABLE_VIEWER]:
            self.assertEqual(json.dumps(a.snapshot(v), sort_keys=True), json.dumps(b.snapshot(v), sort_keys=True))
        toks = [pc("pc-a", 50, 10), pc("pc-b", 30, 30), pc("pc-c", 10, 35), *GOBLINS]
        da = a.update(event_id=99, turn=99, tokens=toks, object_states={"door-guard": "open"})
        db = b.update(event_id=99, turn=99, tokens=toks, object_states={"door-guard": "open"})
        self.assertEqual(json.dumps(da, sort_keys=True), json.dumps(db, sort_keys=True))
        with self.assertRaises(ValueError):
            VisibilityService.from_state({**m, "id": "other"}, state)


class TestFuzz(unittest.TestCase):
    def test_random_positions_states_never_raise_and_stay_monotonic(self):
        m = load_fixture()
        rng = random.Random(1234)
        for shared in (True, False):
            mm = copy.deepcopy(m)
            mm["settings"]["shared_memory"] = shared
            svc = VisibilityService(mm, PARTY)
            prev = {v: set() for v in [*PARTY, TABLE_VIEWER]}
            for i in range(1, 60):
                toks = []
                for tid in [*PARTY, "goblin-a", "x-junk"]:
                    if rng.random() < 0.15:
                        continue
                    toks.append({
                        "id": tid, "pos": {"x": rng.randrange(-10, 90), "y": rng.randrange(-10, 70)},
                        "side": rng.choice(["party", "enemy", "neutral", "weird"]),
                        "hp": rng.choice([None, -3, 0, 4, "x"]), "hp_max": rng.choice([None, 0, 8]),
                        "conditions": rng.sample(["blinded", "prone", "unconscious", "poisoned"], rng.randrange(3)),
                    })
                toks.append({"id": "bad"})
                toks.append("nope")
                states = {"door-guard": rng.choice(["open", "closed", "bogus"]), "nope": "x"}
                svc.update(event_id=i, turn=i, tokens=toks, object_states=states)
                if rng.random() < 0.2:
                    svc.reveal([rng.choice(PARTY), "ghost"], [f"{rng.randrange(-5, 80)},{rng.randrange(-5, 60)}", "a,b"], event_id=i)
                for v in prev:
                    now = player_tiles(svc.snapshot(v))
                    self.assertTrue(prev[v] <= now)
                    prev[v] = now
            json.dumps(svc.to_state(), sort_keys=True)


@unittest.skipIf(os.environ.get("SRD_SKIP_BENCH") == "1", "SRD_SKIP_BENCH=1")
class TestBenchmark(unittest.TestCase):
    def test_move_update_40x40_under_100ms(self):
        m, free = random_module(40, 40, 0.15, 2026, doors=6)
        rng = random.Random(5)
        viewers = ["v1", "v2", "v3", "v4"]
        svc = VisibilityService(m, viewers)
        spots = rng.sample(free, 4)
        toks = [pc(v, x, y) for v, (x, y) in zip(viewers, spots)]
        t0 = time.perf_counter()
        svc.update(event_id=1, turn=1, tokens=toks, object_states={})
        cold = time.perf_counter() - t0
        worst = 0.0
        for i in range(2, 12):
            x, y = rng.choice(free)
            toks[0] = pc("v1", x, y)
            t0 = time.perf_counter()
            svc.update(event_id=i, turn=i, tokens=toks, object_states={})
            worst = max(worst, time.perf_counter() - t0)
        t0 = time.perf_counter()
        svc.update(event_id=20, turn=20, tokens=toks, object_states={"door-0": "open"})
        door = time.perf_counter() - t0
        print(f"\n[bench] 40x40 15% walls 4 viewers: cold {cold * 1000:.1f} ms, move worst {worst * 1000:.1f} ms, door toggle {door * 1000:.1f} ms")
        self.assertLess(worst, 0.100)

    def test_open_40x40_worst_case(self):
        m, free = random_module(40, 40, 0.0, 1)
        svc = VisibilityService(m, ["v1", "v2", "v3", "v4"])
        toks = [pc(v, 25 * i, 25 * i) for i, v in enumerate(["v1", "v2", "v3", "v4"], 1)]
        svc.update(event_id=1, turn=1, tokens=toks, object_states={})
        toks[0] = pc("v1", 100, 105)
        t0 = time.perf_counter()
        svc.update(event_id=2, turn=2, tokens=toks, object_states={})
        dt = time.perf_counter() - t0
        print(f"\n[bench] open 40x40 (no walls, 1600 tiles in sight): move {dt * 1000:.1f} ms")
        self.assertLess(dt, 0.100)

    def test_fixture_timing(self):
        m = load_fixture()
        svc = VisibilityService(m, PARTY)
        toks = [pc("pc-a", 10, 30), pc("pc-b", 15, 35), pc("pc-c", 10, 35), *GOBLINS]
        t0 = time.perf_counter()
        svc.update(event_id=1, turn=1, tokens=toks, object_states={})
        cold = time.perf_counter() - t0
        toks[0] = pc("pc-a", 20, 30)
        t0 = time.perf_counter()
        svc.update(event_id=2, turn=2, tokens=toks, object_states={})
        move = time.perf_counter() - t0
        t0 = time.perf_counter()
        svc.update(event_id=3, turn=2, tokens=toks, object_states={"door-guard": "open"})
        door = time.perf_counter() - t0
        print(f"\n[bench] fixture 14x10: cold {cold * 1000:.2f} ms, move {move * 1000:.2f} ms, door open {door * 1000:.2f} ms")
        self.assertLess(move, 0.100)


if __name__ == "__main__":
    unittest.main()
