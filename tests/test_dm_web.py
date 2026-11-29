"""AI DM web API (`srd2024.dm.web`, `bin/srd-web --dm-module`, #224).

Covers the inherited loopback security model, the lobby and start validation, per-viewer
views, intent fuzzing (every bad body is a 4xx JSON error, never a 500), leak tests on every
serialized response body (hidden tiles, unseen tokens and objects, unrevealed secrets,
story and secret text), and an in-process end-to-end play: lobby start with one human and
two AI seats, moves, the door, the fight, the lever, the vault door, the chest, talking to
Wren, the DM stub's choice prompt, the choice and the resolution.

The real engine is `srd2024.dm.exploration` (#220). Until it is merged, the tests run on
`tests/dm_web_fake.py`, a stand-in built from the real VisibilityService and objects.py,
and the combat steps are skipped.
"""

from __future__ import annotations

import heapq
import http.client
import json
import threading
import unittest
from typing import Any

from srd2024.arena.web_server import build_parser
from srd2024.dm.contracts import tile_id
from srd2024.dm.module import engine_terrain, load_fixture
from srd2024.dm.visibility import VisibilityService
from srd2024.dm.web import DM_MAX_BODY_BYTES, GENERIC_REFUSAL, DMGame, DMServer, ExplorationEngine, load_dm_module, scrub_error
from srd2024.engine.store import RulesStore
from tests.dm_web_fake import FakeEngine

try:  # pragma: no cover - depends on whether #220 is merged
    import srd2024.dm.exploration  # noqa: F401

    REAL_ENGINE = True
except ImportError:  # pragma: no cover
    REAL_ENGINE = False

NEEDS_220 = "needs the real exploration engine (srd2024.dm.exploration, #220), not merged into this branch yet"
SEATS = [
    {"seat_id": "bram", "prefab_id": "bram", "seat": "human"},
    {"seat_id": "talia", "prefab_id": "talia", "seat": "ai"},
    {"seat_id": "aldric", "prefab_id": "aldric", "seat": "ai"},
]
_RULES: RulesStore | None = None


def rules() -> RulesStore:
    global _RULES
    if _RULES is None:
        _RULES = RulesStore()
    return _RULES


def make_engine() -> Any:
    return ExplorationEngine(rules()) if REAL_ENGINE else FakeEngine(rules())


class _Live:
    """A DM server on 127.0.0.1:0 in a background thread, plus a tiny client."""

    def __init__(self, module: dict[str, Any] | None = None, engine_factory: Any = make_engine) -> None:
        self.module = module or load_fixture()
        self.game = DMGame(self.module, engine_factory=engine_factory, seed=7)
        self.server = DMServer(self.game, port=0)
        self.port = self.server.port
        self.token = self.server.token
        self.origin = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.bodies: list[tuple[str, str]] = []  # (viewer, raw body) of every 2xx/4xx response

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def raw(self, method: str, path: str, *, body: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=120)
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

    def api(self, method: str, path: str, payload: Any = None, *, viewer: str = "table", raw_body: bytes | None = None, **extra: str) -> tuple[int, Any]:
        headers = {"Authorization": f"Bearer {self.token}", "Origin": self.origin}
        body = None
        if method == "POST":
            headers["Content-Type"] = "application/json"
            body = raw_body if raw_body is not None else json.dumps(payload if payload is not None else {}).encode()
        headers.update(extra)
        status, hdrs, data = self.raw(method, path, body=body, headers=headers)
        text = data.decode()
        self.bodies.append((viewer, text))
        assert hdrs.get("content-type", "").startswith("application/json"), (status, text[:200])
        return status, json.loads(text or "null")

    def start(self) -> dict[str, Any]:
        status, body = self.api("POST", "/api/dm/start", {"seats": SEATS})
        assert status == 200, body
        return body

    def intent(self, intent: dict[str, Any], viewer: str = "bram") -> tuple[int, Any]:
        return self.api("POST", "/api/dm/intent", {"viewer": viewer, "intent": intent}, viewer=viewer)


# ---------------------------------------------------------------------------
# Leak checks (the test reads true state in-process; players only get HTTP bodies)
# ---------------------------------------------------------------------------


def _story_strings(module: dict[str, Any]) -> list[str]:
    out: list[str] = []

    def walk(node: Any, key: str | None) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, k)
        elif isinstance(node, list):
            for v in node:
                walk(v, key)
        elif isinstance(node, str) and key in ("story", "text", "hook", "description") and len(node) >= 12:
            out.append(node)

    for k in ("rooms", "objects", "cast", "items", "secrets", "resolutions"):
        walk(module.get(k), k)
    for k in ("hook", "description"):
        if isinstance(module.get(k), str):
            out.append(module[k])
    return out


def _all_tiles(module: dict[str, Any]) -> list[str]:
    b = module["map"]["bounds"]
    return [f"{x},{y}" for y in range(b["min_y"], b["max_y"] + 1, 5) for x in range(b["min_x"], b["max_x"] + 1, 5)]


def _revealed(state: dict[str, Any]) -> set[str]:
    out = set((state.get("objects") or {}).get("secrets_revealed") or [])
    sec = state.get("secrets")
    if isinstance(sec, dict):
        out |= set(sec)
    return out


class LeakChecker:
    def __init__(self, test: unittest.TestCase, live: _Live) -> None:
        self.t = test
        self.live = live
        self.module = live.module
        self.story = _story_strings(self.module)
        self.tiles = _all_tiles(self.module)
        self.checked = 0

    def check_new(self) -> None:
        """Check every response body received since the last call, against the true
        state now (memory is monotonic, so 'hidden now' means 'never seen')."""
        st = self.live.game.state
        bodies, self.live.bodies = self.live.bodies, []
        if st is None:
            for _, text in bodies:
                for s in self.story:
                    self.t.assertNotIn(s, text)
            return
        vis = VisibilityService.from_state(st["module"], st["visibility"])
        revealed = _revealed(st)
        secret_ids = [s["id"] for s in self.module.get("secrets") or [] if s["id"] not in revealed]
        unseen_cast = [c["id"] for c in self.module.get("cast") or [] if vis.tile_state("table", tile_id(c["pos"])) == "hidden"]
        unseen_obj = [
            o["id"] for o in self.module.get("objects") or [] if o.get("hidden") or vis.tile_state("table", tile_id(o["pos"])) == "hidden"
        ]
        for viewer, text in bodies:
            self.checked += 1
            for s in self.story:
                self.t.assertNotIn(s, text, f"story/secret text leaked to {viewer}")
            for sid in secret_ids:
                self.t.assertNotIn(sid, text, f"unrevealed secret id {sid} leaked to {viewer}")
            for cid in unseen_cast:
                self.t.assertNotIn(f'"{cid}"', text, f"unseen token {cid} leaked to {viewer}")
            for oid in unseen_obj:
                self.t.assertNotIn(f'"{oid}"', text, f"unseen object {oid} leaked to {viewer}")
            for tid in self.tiles:
                if vis.tile_state(viewer if viewer in vis.party_ids else "table", tid) == "hidden":
                    self.t.assertNotIn(f'"{tid}"', text, f"hidden tile {tid} leaked to {viewer}")
            for key in ('"hp_after"', '"target_ac"', '"scope": "dm"', '"dm_error"', '"result_dm"'):
                self.t.assertNotIn(key, text, f"{key} leaked to {viewer}")
            body = json.loads(text)
            self._check_tokens(body, viewer)

    def _check_tokens(self, body: Any, viewer: str) -> None:
        view = body.get("view") or body.get("table") if isinstance(body, dict) else None
        if not isinstance(view, dict):
            return
        snap = view["map"]
        for tok in snap["tokens"]:
            if tok["side"] != "party":
                self.t.assertNotIn("hp", tok, "enemies show an hp band, never numbers")
            if tok["id"] == viewer:
                continue
            self.t.assertEqual(snap["visibility"].get(tile_id(tok["pos"])), "visible", f"token {tok['id']} on a non-visible tile for {viewer}")


# ---------------------------------------------------------------------------
# Test driver: true-state pathing so the script can play either engine
# ---------------------------------------------------------------------------


def _positions(st: dict[str, Any]) -> dict[str, dict[str, int]]:
    cs = (st.get("combat") or {}).get("state") if st.get("mode") == "combat" else None
    if cs:
        return {cid: c["position"] for cid, c in cs["combatants"].items() if c.get("alive", True)}
    pos = dict(st["positions"])
    for c in st["module"].get("cast") or []:
        rec = (st.get("cast") or {}).get(c["id"]) or {}
        if not rec.get("removed"):
            pos[c["id"]] = rec.get("pos") or c["pos"]
    return pos


def _obj_state(st: dict[str, Any], oid: str) -> str:
    return st["objects"]["objects"][oid]["state"]


def _path(st: dict[str, Any], actor: str, goals: set[tuple[int, int]]) -> list[tuple[int, int]] | None:
    from srd2024.dm.objects import blocking_states

    mod = st["module"]
    walls = {(w[0], w[1]) for w in engine_terrain(mod, blocking_states(mod, st["objects"]))["walls"]}
    pos = _positions(st)
    others = {(p["x"], p["y"]) for k, p in pos.items() if k != actor}
    b = mod["map"]["bounds"]
    start = (pos[actor]["x"], pos[actor]["y"])
    goals = goals - others - walls
    dist = {start: 0}
    prev: dict[tuple[int, int], tuple[int, int]] = {}
    heap = [(0, start)]
    while heap:
        d, cur = heapq.heappop(heap)
        if cur in goals:
            path = [cur]
            while path[-1] != start:
                path.append(prev[path[-1]])
            return path[::-1]
        if d > dist[cur]:
            continue
        for dx in (-5, 0, 5):
            for dy in (-5, 0, 5):
                n = (cur[0] + dx, cur[1] + dy)
                if (dx == dy == 0) or n in walls or n in others or not (b["min_x"] <= n[0] <= b["max_x"] and b["min_y"] <= n[1] <= b["max_y"]):
                    continue
                if dx and dy and ((cur[0] + dx, cur[1]) in walls or (cur[0], cur[1] + dy) in walls):
                    continue
                if d + 5 < dist.get(n, 1 << 30):
                    dist[n] = d + 5
                    prev[n] = cur
                    heapq.heappush(heap, (d + 5, n))
    return None


def _adjacent(pos: dict[str, int]) -> set[tuple[int, int]]:
    return {(pos["x"] + dx, pos["y"] + dy) for dx in (-5, 0, 5) for dy in (-5, 0, 5) if dx or dy}


class _Script:
    def __init__(self, test: unittest.TestCase, live: _Live, leaks: LeakChecker) -> None:
        self.t = test
        self.live = live
        self.leaks = leaks
        self.last: dict[str, Any] = {}
        self.hooks: list[dict[str, Any]] = []
        self.deltas: list[dict[str, Any]] = []
        self.attacked_or_moved = 0

    @property
    def st(self) -> dict[str, Any]:
        return self.live.game.state  # type: ignore[return-value]

    def act(self, intent: dict[str, Any], *, ok: bool | None = True) -> dict[str, Any]:
        status, body = self.live.intent(intent)
        self.leaks.check_new()
        self.t.assertIn(status, (200, 422), body)
        if ok is True:
            self.t.assertEqual(status, 200, body)
        if status == 200:
            self.last = body
            self.hooks.extend(body["hooks"])
            self.deltas.extend(body["deltas"])
            for d in body["deltas"]:
                self.t.assertEqual(d["viewer_id"], "bram")
        return body

    def walk_to(self, goals: set[tuple[int, int]], max_turns: int = 25) -> bool:
        for _ in range(max_turns):
            if self.st["mode"] != "exploration":
                return False
            here = _positions(self.st)["bram"]
            if (here["x"], here["y"]) in goals:
                return True
            path = _path(self.st, "bram", goals)
            if path is None:  # an AI teammate stands in a doorway: let the table move on
                self.act({"type": "wait", "actor_id": "bram"})
                continue
            hop = path[min(len(path) - 1, 6)]
            self.act({"type": "move", "actor_id": "bram", "to": {"x": hop[0], "y": hop[1]}})
        return False

    def use(self, oid: str, action: str, until: set[str], tries: int = 25) -> bool:
        obj = next(o for o in self.live.module["objects"] if o["id"] == oid)
        for _ in range(tries):
            if _obj_state(self.st, oid) in until:
                return True
            if self.st["mode"] != "exploration":
                return False
            if not self.walk_to(_adjacent(obj["pos"])):
                return False
            self.act({"type": "interact", "actor_id": "bram", "object": {"object_id": oid, "action": action}}, ok=None)
        return _obj_state(self.st, oid) in until

    def fight(self, max_turns: int = 40) -> None:
        for _ in range(max_turns):
            if self.st["mode"] != "combat":
                return
            ctl = self.last.get("controls") or {}
            if not ctl.get("your_turn"):
                self.act({"type": "end_turn", "actor_id": "bram"}, ok=None)
                continue
            cs = self.st["combat"]["state"]
            me = cs["combatants"]["bram"]["position"]
            enemies = [
                (cid, c["position"]) for cid, c in cs["combatants"].items() if c.get("side") != cs["combatants"]["bram"].get("side") and c.get("alive", True) and c.get("hp", 1) > 0
            ]
            weapon = (ctl.get("weapons") or [{}])[0].get("slug")
            adj = [cid for cid, p in enemies if max(abs(p["x"] - me["x"]), abs(p["y"] - me["y"])) <= 5]
            if not adj and enemies:
                goals: set[tuple[int, int]] = set()
                for _, p in enemies:
                    goals |= _adjacent(p)
                path = _path(self.st, "bram", goals)
                steps = int(ctl.get("movement_remaining_ft") or 0) // 5
                if path and steps:
                    hop = path[min(len(path) - 1, steps)]
                    body = self.act({"type": "move", "actor_id": "bram", "to": {"x": hop[0], "y": hop[1]}}, ok=None)
                    if body.get("ok") and self.st["mode"] == "combat":
                        me = self.st["combat"]["state"]["combatants"]["bram"]["position"]
                        adj = [cid for cid, p in enemies if max(abs(p["x"] - me["x"]), abs(p["y"] - me["y"])) <= 5]
                        self.attacked_or_moved += 1
            if adj:
                self.attacked_or_moved += 1
                intent = {"type": "attack", "actor_id": "bram", "target_id": adj[0]}
                if weapon:
                    intent["weapon"] = weapon
                self.act(intent, ok=None)
            if self.st["mode"] == "combat":
                self.act({"type": "end_turn", "actor_id": "bram"}, ok=None)


class DMWebSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.live = _Live()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.live.close()

    def test_static_allowlist_and_headers(self) -> None:
        status, hdrs, body = self.live.raw("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b'id="dm-chronicle" data-owner="dm-swarm"', body)
        self.assertIn("default-src 'none'", hdrs["content-security-policy"])
        for path in ("/dm/dm.js", "/dm/dm-model.js", "/dm/dm-map.js", "/dm/dm-chronicle.js", "/dm/dm.css", "/styles.css"):
            self.assertEqual(self.live.raw("GET", path)[0], 200, path)
        for path in ("/tabletop.js", "/dm/../../README.md", "/src/srd2024/dm/fixtures/lamplighters-vault.module.json", "/dm/"):
            self.assertEqual(self.live.raw("GET", path)[0], 404, path)

    def test_token_host_origin_checks(self) -> None:
        lob = "/api/dm/lobby"
        self.assertEqual(self.live.raw("GET", lob)[0], 401)
        self.assertEqual(self.live.raw("GET", lob, headers={"Authorization": "Bearer nope"})[0], 403)
        auth = {"Authorization": f"Bearer {self.live.token}"}
        self.assertEqual(self.live.raw("GET", lob, headers=auth)[0], 200)
        self.assertEqual(self.live.raw("GET", lob, headers={**auth, "Host": "evil.example:80"})[0], 403)
        self.assertEqual(self.live.raw("GET", lob, headers={**auth, "Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.live.raw("GET", lob, headers={**auth, "Sec-Fetch-Site": "cross-site"})[0], 403)
        body = json.dumps({"seats": SEATS}).encode()
        # POST without Origin, wrong content type, chunked, oversized.
        self.assertEqual(self.live.raw("POST", "/api/dm/start", body=body, headers={**auth, "Content-Type": "application/json"})[0], 403)
        o = {**auth, "Origin": self.live.origin}
        self.assertEqual(self.live.raw("POST", "/api/dm/start", body=body, headers={**o, "Content-Type": "text/plain"})[0], 415)
        big = b'{"seats": "' + b"x" * (DM_MAX_BODY_BYTES + 10) + b'"}'
        self.assertEqual(self.live.raw("POST", "/api/dm/start", body=big, headers={**o, "Content-Type": "application/json"})[0], 413)
        self.assertEqual(self.live.api("PUT", "/api/dm/start")[0], 405)
        self.assertEqual(self.live.api("GET", "/api/dm/start")[0], 405)
        self.assertEqual(self.live.api("POST", "/api/dm/lobby", {})[0], 405)
        self.assertEqual(self.live.api("GET", "/api/dm/dm")[0], 404)
        self.assertEqual(self.live.api("GET", "/api/state")[0], 404)  # no tabletop routes in DM mode

    def test_bind_and_cli(self) -> None:
        with self.assertRaises(ValueError):
            DMServer(DMGame(load_fixture(), engine_factory=make_engine), host="0.0.0.0")
        args = build_parser().parse_args(["--dm-module", "fixture"])
        self.assertEqual(args.dm_module, "fixture")
        self.assertEqual(load_dm_module("fixture")["id"], "lamplighters-vault")
        with self.assertRaises(ValueError):
            load_dm_module("/nonexistent/module.json")

    def test_scrub_error(self) -> None:
        forbidden = ["goblin-a", "Wren"]
        self.assertEqual(scrub_error("it is goblin-a's turn", forbidden), GENERIC_REFUSAL)
        self.assertEqual(scrub_error("no path\x00 there", forbidden), "no path there")
        self.assertEqual(scrub_error("", forbidden), GENERIC_REFUSAL)


class DMWebFlowTests(unittest.TestCase):
    """Lobby, start validation, views and fuzz, on a fresh server per test."""

    def setUp(self) -> None:
        self.live = _Live()
        self.leaks = LeakChecker(self, self.live)

    def tearDown(self) -> None:
        self.live.close()

    def test_lobby_is_minimal(self) -> None:
        status, body = self.live.api("GET", "/api/dm/lobby")
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {"module", "settings", "prefabs", "started", "seats"})
        self.assertEqual(body["settings"], {"min_party": 1, "max_party": 3})
        self.assertEqual([set(p) for p in body["prefabs"]], [{"id", "name"}] * 3)
        self.assertFalse(body["started"])
        self.assertNotIn("spec", json.dumps(body))
        self.assertEqual(self.live.api("GET", "/api/dm/view?viewer=bram")[0], 409)
        self.assertEqual(self.live.api("GET", "/api/dm/table")[0], 409)
        self.leaks.check_new()

    def test_start_validation_fuzz(self) -> None:
        bad = [
            {},
            {"seats": "bram"},
            {"seats": []},
            {"seats": SEATS + [{"seat_id": "extra", "prefab_id": "bram", "seat": "ai"}]},
            {"seats": [{"seat_id": "bram", "prefab_id": "nobody", "seat": "human"}]},
            {"seats": [{"seat_id": "bram", "prefab_id": "bram", "seat": "robot"}]},
            {"seats": [{"seat_id": "bram", "prefab_id": "bram", "seat": "ai"}]},
            {"seats": [{"seat_id": "Bram Ironhand!", "prefab_id": "bram", "seat": "human"}]},
            {"seats": [{"seat_id": "goblin-a", "prefab_id": "bram", "seat": "human"}]},
            {"seats": [{"seat_id": "a", "prefab_id": "bram", "seat": "human"}, {"seat_id": "a", "prefab_id": "talia", "seat": "ai"}]},
            {"seats": [{"seat_id": "bram", "prefab_id": "bram", "seat": "human", "spec": {"name": "x"}}]},
            {"seats": [["bram", "bram", "human"]]},
            {"seats": [{"seat_id": 5, "prefab_id": "bram", "seat": "human"}]},
            {"seats": SEATS, "seed": 1},
        ]
        for payload in bad:
            status, body = self.live.api("POST", "/api/dm/start", payload)
            self.assertTrue(400 <= status < 500, (payload, status, body))
            self.assertIsInstance(body.get("error"), str)
        for raw in (b"{", b"[]", b"null", b'"x"', b"\xff\xfe", b'{"seats": ' + b"[" * 200 + b"]" * 200 + b"}"):
            status, body = self.live.api("POST", "/api/dm/start", raw_body=raw)
            self.assertTrue(400 <= status < 500, (raw[:20], status))
        self.live.start()
        self.assertEqual(self.live.api("POST", "/api/dm/start", {"seats": SEATS})[0], 409)
        status, lob = self.live.api("GET", "/api/dm/lobby")
        self.assertTrue(lob["started"])
        self.assertEqual([s["seat_id"] for s in lob["seats"]], ["bram"])  # human seats only
        self.leaks.check_new()

    def test_views_are_per_human_seat(self) -> None:
        self.live.start()
        status, v = self.live.api("GET", "/api/dm/view?viewer=bram", viewer="bram")
        self.assertEqual(status, 200)
        self.assertEqual(v["view"]["viewer_id"], "bram")
        self.assertEqual(v["view"]["map"]["viewer_id"], "bram")
        self.assertEqual(v["viewers"], ["bram"])
        self.assertTrue(v["controls"]["your_turn"])
        for q in ("viewer=talia", "viewer=table", "viewer=goblin-a", "viewer=", "x=1", "viewer=bram&viewer=bram", "viewer=bram&debug=1", ""):
            status, body = self.live.api("GET", f"/api/dm/view?{q}")
            self.assertTrue(400 <= status < 500, (q, status, body))
        status, t = self.live.api("GET", "/api/dm/table")
        self.assertEqual(status, 200)
        self.assertEqual(t["table"]["map"]["viewer_id"], "table")
        self.assertEqual(self.live.api("GET", "/api/dm/table?viewer=bram")[0], 400)
        self.leaks.check_new()
        self.assertGreater(self.leaks.checked, 5)

    def test_intent_fuzz(self) -> None:
        self.live.start()
        before = json.dumps(self.live.game.state, sort_keys=True)
        cases: list[Any] = [
            {},
            {"viewer": "bram"},
            {"intent": {"type": "wait"}},
            {"viewer": "bram", "intent": "wait"},
            {"viewer": "bram", "intent": None},
            {"viewer": "bram", "intent": {"type": "wait"}, "extra": 1},
            {"viewer": "talia", "intent": {"type": "wait", "actor_id": "talia"}},  # an AI seat
            {"viewer": "bram", "intent": {"type": "wait", "actor_id": "talia"}},  # not your actor
            {"viewer": "bram", "intent": {"type": "wait", "actor_id": "goblin-a"}},
            {"viewer": "bram", "intent": {"type": "interact", "object": {"actor_id": "talia", "object_id": "door-guard", "action": "open"}}},
            {"viewer": "bram", "intent": {"type": "fly", "actor_id": "bram"}},
            {"viewer": "bram", "intent": {"type": "attack", "actor_id": "bram", "target_id": "goblin-a"}},  # combat-only here
            {"viewer": "bram", "intent": {"type": "start_encounter", "actor_id": "bram"}},
            {"viewer": "bram", "intent": {"type": "move", "actor_id": "bram"}},
            {"viewer": "bram", "intent": {"type": "move", "actor_id": "bram", "to": [15, 30]}},
            {"viewer": "bram", "intent": {"type": "move", "actor_id": "bram", "to": {"x": "15", "y": 30}}},
            {"viewer": "bram", "intent": {"type": "move", "actor_id": "bram", "to": {"x": 12, "y": 30}}},
            {"viewer": "bram", "intent": {"type": "move", "actor_id": "bram", "to": {"x": 10**9, "y": 30}}},
            {"viewer": "bram", "intent": {"type": "move", "actor_id": "bram", "to": {"x": True, "y": 30}}},
            {"viewer": "bram", "intent": {"type": "move", "actor_id": "bram", "to": {"x": 15, "y": 30, "z": 0}}},
            {"viewer": "bram", "intent": {"type": "talk", "actor_id": "bram", "target_id": "wren", "text": "x" * 3000}},
            {"viewer": "bram", "intent": {"type": "talk", "actor_id": "bram", "target_id": "wren", "text": 5}},
            {"viewer": "bram", "intent": {"type": "interact", "actor_id": "bram", "object": "door-guard"}},
            {"viewer": "bram", "intent": {"type": "interact", "actor_id": "bram", "object": {"object_id": "x" * 500, "action": "open"}}},
            {"viewer": "bram", "intent": {"type": "interact", "actor_id": "bram", "object": {"object_id": "door-guard", "action": "open", "dc": 1}}},
            {"viewer": ["bram"], "intent": {"type": "wait"}},
            {"viewer": "bram", "intent": {"type": ["wait"]}},
        ]
        for payload in cases:
            status, body = self.live.api("POST", "/api/dm/intent", payload, viewer="bram")
            self.assertTrue(400 <= status < 500, (payload, status, body))
            self.assertIsInstance(body.get("error"), str)
        # Engine-level refusals: 422 with a scrubbed error, state unchanged.
        for intent in (
            {"type": "move", "actor_id": "bram", "to": {"x": 0, "y": 0}},  # a wall
            {"type": "move", "actor_id": "bram", "to": {"x": 60, "y": 40}},  # far away
            {"type": "interact", "actor_id": "bram", "object": {"object_id": "chest-01", "action": "open"}},  # unseen
            {"type": "interact", "actor_id": "bram", "object": {"object_id": "nothing", "action": "open"}},
        ):
            status, body = self.live.intent(intent)
            self.assertEqual(status, 422, (intent, body))
            self.assertFalse(body["ok"])
            self.assertNotIn("goblin", body["error"].lower())
            if intent["type"] == "interact":
                self.assertEqual(body["rejection"]["reason"], "unknown_object", "an unseen object reads like a missing one")
                self.assertEqual(body["rejection"]["object_id"], "")
        for raw in (b"{", b"[1]", b'{"viewer": "bram", "intent": {"type": "wait"', b"\x00\x01"):
            status, _ = self.live.api("POST", "/api/dm/intent", raw_body=raw)
            self.assertTrue(400 <= status < 500, raw)
        self.assertEqual(json.dumps(self.live.game.state, sort_keys=True), before)
        self.leaks.check_new()


class _DMErrorEngine(FakeEngine):
    """Every step is refused with a DM-scope detail, as the real engine does for combat errors."""

    def step(self, state: dict[str, Any], intent: dict[str, Any]) -> dict[str, Any]:
        return {"status": "invalid_intent", "error": "That isn't possible right now.", "dm_error": "DM-ONLY goblin-b at 55,40 hp 7", "state": state, "events": [], "hooks": [], "deltas": {}}


class DMWebDMErrorTests(unittest.TestCase):
    def test_dm_error_never_reaches_a_player(self) -> None:
        live = _Live(engine_factory=lambda: _DMErrorEngine(rules()))
        try:
            live.start()
            for intent in ({"type": "wait", "actor_id": "bram"}, {"type": "move", "actor_id": "bram", "to": {"x": 15, "y": 30}}):
                status, body = live.intent(intent)
                self.assertEqual(status, 422)
                self.assertEqual(body["error"], "That isn't possible right now.")
            for _, text in live.bodies:
                self.assertNotIn("dm_error", text)
                self.assertNotIn("DM-ONLY", text)
        finally:
            live.close()


class DMWebEndToEndTests(unittest.TestCase):
    """Lobby start (1 human + 2 AI), moves, door, fight, lever, vault door, chest, talk, choice, resolution."""

    def _play(self, live: _Live, real: bool) -> None:
        leaks = LeakChecker(self, live)
        s = _Script(self, live, leaks)
        self.assertEqual(live.api("GET", "/api/dm/lobby")[0], 200)
        start = live.start()
        self.assertEqual(start["viewers"], ["bram"])
        self.assertEqual([x["seat"] for x in start["seats"]], ["human", "ai", "ai"])
        status, v = live.api("GET", "/api/dm/view?viewer=bram", viewer="bram")
        self.assertEqual(status, 200)
        live.api("GET", "/api/dm/table")
        leaks.check_new()
        self.assertNotIn("40,30", set(v["view"]["map"]["visibility"]), "the guardroom starts unseen")

        # Moves, then the guard door.
        self.assertTrue(s.use("door-guard", "open", {"open"}))
        self.assertTrue(any(h["hook"] == "object_used" for h in s.hooks))
        status, v = live.api("GET", "/api/dm/view?viewer=bram", viewer="bram")
        leaks.check_new()
        door = next(t for t in v["view"]["map"]["tiles"] if t["id"] == "25,30")
        self.assertFalse(door["blocks_move"], "the open door no longer blocks")
        self.assertTrue(any(int(t.split(",")[0]) >= 30 for t in v["view"]["map"]["visibility"]), "the open door shows the guardroom")
        self.assertTrue(all(h["scope"] != "dm" for h in s.hooks))

        # Into the guardroom. The real engine starts the fight there (or as soon as the
        # goblins see the open door).
        s.walk_to({(30, 30)}, max_turns=3)
        if real:
            self.assertTrue(any(h["hook"] == "encounter_start" for h in s.hooks))
            self.assertEqual(s.st["mode"], "combat")
            self.assertEqual(s.last["mode"], "combat")
            self.assertTrue(any(w.get("slug") for w in s.last["controls"]["weapons"]))
            s.fight()
            self.assertGreater(s.attacked_or_moved, 0, "Bram took a combat action")
            live.api("GET", "/api/dm/view?viewer=bram", viewer="bram")
            live.api("GET", "/api/dm/table")
            leaks.check_new()  # after the fight
            if s.st["mode"] == "ended":
                return
            self.assertEqual(s.st["mode"], "exploration")

        # Lever, vault door, vault, chest.
        self.assertTrue(s.use("lever-01", "pull", {"down"}, tries=30))
        self.assertTrue(s.use("vault-door", "bash", {"open", "broken"}, tries=30))
        vault = {(x, y) for x in range(5, 21, 5) for y in range(5, 16, 5)}
        self.assertTrue(s.walk_to(vault))
        self.assertTrue(s.use("chest-01", "open", {"open", "empty"}, tries=4))
        live.api("GET", "/api/dm/view?viewer=bram", viewer="bram")
        live.api("GET", "/api/dm/table")
        leaks.check_new()  # after the chest
        results = [h["payload"]["result"] for h in s.hooks if h["hook"] == "object_used"]
        self.assertTrue(any(r["object_id"] == "chest-01" for r in results))
        for r in results:  # PlayerObjectResult: no DC, no object HP, no linked effects
            self.assertFalse({"object_hp", "linked_effects", "costs"} & set(r))
            self.assertTrue(all("dc" not in roll for roll in r["rolls"]))
        if real:
            # Talk to Wren; the DM stub has opened the vault choice for the human seat.
            wren = next(c for c in live.module["cast"] if c["id"] == "wren")
            self.assertTrue(s.walk_to(_adjacent(wren["pos"])))
            s.act({"type": "talk", "actor_id": "bram", "target_id": "wren", "text": "Who chained you here, and why?"})
            leaks.check_new()
            oc = s.last.get("open_choice")
            self.assertIsNotNone(oc, "the DM stub opened the vault choice")
            module_choice = next(c for c in live.module["choices"] if c["id"] == oc["choice_id"])
            self.assertEqual(oc["prompt"], module_choice["prompt"])
            self.assertEqual(oc["for_actor_ids"], ["bram"])
            self.assertTrue(any(h["hook"] == "choice_prompt" for h in s.hooks))
            s.act({"type": "choose", "actor_id": "bram", "choice_id": oc["choice_id"], "option_id": oc["options"][1]["id"]})
            self.assertEqual(s.last["mode"], "ended")
            res = [h for h in s.hooks if h["hook"] == "resolution"]
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["payload"]["resolution_id"], module_choice["options"][1]["resolution"])
            live.api("GET", "/api/dm/view?viewer=bram", viewer="bram")
            live.api("GET", "/api/dm/table")
            self.assertEqual(live.intent({"type": "wait", "actor_id": "bram"})[0], 409)
            leaks.check_new()  # after the resolution
        self.assertGreater(leaks.checked, 10)

    def test_play_through(self) -> None:
        """The real engine when merged (with the fight); the stand-in otherwise."""
        live = _Live()
        try:
            self._play(live, REAL_ENGINE)
        finally:
            live.close()

    def test_play_through_standin_reaches_the_chest(self) -> None:
        """Deterministic path to the chest (AI seats only wait), so the after-chest leak check always runs."""
        live = _Live(engine_factory=lambda: FakeEngine(rules()))
        try:
            self._play(live, False)
            st = live.game.state
            self.assertNotEqual(st["objects"]["objects"]["chest-01"]["state"], "closed")
        finally:
            live.close()

    def test_combat_steps(self) -> None:
        """Marker: without #220 there is no combat, so the fight in test_play_through is skipped."""
        if not REAL_ENGINE:
            self.skipTest(NEEDS_220)


if __name__ == "__main__":
    unittest.main()
