"""CoS 5198 (Infra Ops deploy blockers), item 1: the gateway service runs the demo front.

With ``demo`` in gateway.json, the one gateway process owns the public port and serves the
signed demo API there (CoS 5214: ``/v1/*`` and ``/healthz`` only). A demo session's process gets
its broker access from the gateway's ChildManager, like a playtest child: its own key, valid
while it lives, and nothing else of the gateway's environment. Its broker runs are charged to
one fixed ``demo`` tester (CoS 5214 (a)), and the end event carries what the session cost."""

from __future__ import annotations

import http.client
import json
import os
import secrets
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from srd2024.gateway.config import ConfigError, config_from_dict
from srd2024.gateway.demo_front import sign
from srd2024.gateway.server import Gateway
from tests.test_gateway import FAKE_CHILD, ORIGIN
from tests.test_gateway_dm_f8 import FakeOpenAITransport

CHILD = Path(__file__).resolve().parent / "fixtures" / "demo_broker_child.py"
SECRET = b"s" * 32
NEW = {"module": "lamplighters-vault", "character": "kaelen", "limit": {"limit_type": "turns", "limit_value": 5}}


def raw_config(tmp: Path, **over: Any) -> dict[str, Any]:
    secret = tmp / "demo.secret"
    secret.write_bytes(SECRET)
    secret.chmod(0o600)
    raw = {
        "public_origin": ORIGIN, "data_dir": str(tmp / "gw"), "srd_web_cmd": [sys.executable, str(FAKE_CHILD)],
        "provider": {"base_url": "https://provider.example.test/v1", "model": "gemini-4-neon", "api": "openai",
                     "api_key_env": "DEMO_SERVICE_TEST_KEY_UNUSED", "thinking_level": "none",
                     "pricing": {"input_per_mtok": 3.0, "output_per_mtok": 15.0}},
        "caps": {"per_run_usd": 1.0, "per_tester_day_usd": 5.0, "global_day_usd": 25.0},
        "dm_enabled": True, "dm_tools": True, "narrator": "broker",
        "demo": {"secret_file": str(secret), "run_state": str(tmp / "run.json"),
                 "deadline_epoch": time.time() + 600, "session_cap": 3,
                 "child_argv": [sys.executable, str(CHILD)], "save_dir": str(tmp / "saves"),
                 "outbox": str(tmp / "outbox")},
    }
    raw.update(over)
    return raw


def _events(resp) -> list[dict]:
    out, cur = [], {}
    for line in resp.read().decode().splitlines():
        if line.startswith("event: "):
            cur["event"] = line[7:]
        elif line.startswith("data: "):
            cur["data"] = json.loads(line[6:])
            out.append(cur)
            cur = {}
    return out


class DemoServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        (self.tmp / "saves").mkdir()
        self.transport = FakeOpenAITransport()
        os.environ["DEMO_SERVICE_PARENT_ONLY"] = "must-not-reach-the-child"
        self.addCleanup(os.environ.pop, "DEMO_SERVICE_PARENT_ONLY", None)
        self.gw = Gateway(config_from_dict(raw_config(self.tmp)), transport=self.transport,
                          api_key=secrets.token_urlsafe(24))
        self.gw.start()
        self.addCleanup(self.gw.shutdown)
        self.port = self.gw.public_server.server_address[1]

    def call(self, method: str, path: str, obj: Any = None, *, signed: bool = True):
        body = json.dumps(obj).encode() if obj is not None else b""
        h = {"Content-Type": "application/json", "Host": "play.example.test"}
        if signed:
            ts, n = str(int(time.time())), secrets.token_hex(16)
            h.update({"X-Demo-Principal": "prn_test", "X-Demo-Timestamp": ts, "X-Demo-Nonce": n,
                      "X-Demo-Signature": sign(SECRET, method, path, ts, n, "prn_test", body)})
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request(method, path, body=body, headers=h)
        return c.getresponse()

    def test_a_demo_child_reaches_the_broker_and_end_carries_spent_usd(self) -> None:
        (session,) = _events(self.call("POST", "/v1/sessions", NEW))
        sid = session["data"]["session_id"]
        # the child's broker access came from the gateway, and nothing else of its environment
        self.assertEqual(session["data"]["env"], ["OPENDM_BROKER_GAME_ID", "PYTHONDONTWRITEBYTECODE",
                                                  "SRD_BROKER_CHILD_KEY", "SRD_BROKER_URL"])
        self.assertEqual(len(self.transport.calls), 1)  # one real model call, through the broker
        run = self.gw.store.one("SELECT tester_id, game_id, cost_usd FROM runs")
        self.assertEqual(run["game_id"], sid)
        self.assertEqual(self.gw.store.tester_by_handle("demo")["id"], run["tester_id"])
        cost = float(run["cost_usd"])
        self.assertGreater(cost, 0)
        (end,) = _events(self.call("POST", f"/v1/sessions/{sid}/end"))
        self.assertEqual(end["event"], "end")
        self.assertAlmostEqual(end["data"]["spent_usd"], cost)

    def test_6172_a_paid_lane_session_is_charged_to_the_paid_tester_and_its_own_day_cap(self) -> None:
        paid = str(self.gw.store.tester_by_handle("paid")["id"])
        self.assertEqual(self.gw.broker.paid_testers, {paid})
        (session,) = _events(self.call("POST", "/v1/sessions", {**NEW, "lane": "paid"}))
        sid = session["data"]["session_id"]
        self.assertEqual(self.gw.demo.current.lane, "paid")
        run = self.gw.store.one("SELECT tester_id, game_id FROM runs")
        self.assertEqual((str(run["tester_id"]), run["game_id"]), (paid, sid), "the paid tester, not the demo's")
        self.assertNotEqual(paid, str(self.gw.store.tester_by_handle("demo")["id"]))
        (end,) = _events(self.call("POST", f"/v1/sessions/{sid}/end"))
        self.assertEqual(end["event"], "end")

    def test_the_session_s_key_dies_with_it(self) -> None:
        (session,) = _events(self.call("POST", "/v1/sessions", NEW))
        sid = session["data"]["session_id"]
        self.assertEqual(len(self.gw.children._demo), 1)
        _events(self.call("POST", f"/v1/sessions/{sid}/end"))
        proc = self.gw.demo.current.proc
        proc.wait(10)
        self.assertIsNone(self.gw.children.tester_for_key("anything"))
        self.assertEqual(self.gw.children._demo, {})

    def test_unsigned_demo_requests_get_401(self) -> None:
        self.assertEqual(self.call("POST", "/v1/sessions", NEW, signed=False).status, 401)

    def test_demo_mode_refuses_invites_gw_and_the_playtest_app(self) -> None:
        """CoS 5214: the public port serves /v1/* and /healthz, nothing else."""
        self.assertEqual(self.call("GET", "/healthz", signed=False).status, 200)
        for method, path in (("GET", "/i/abcdefghijklmnopqrstuvwx"), ("GET", "/gw/feedback"),
                             ("POST", "/gw/feedback"), ("GET", "/"), ("GET", "/api/state")):
            with self.subTest(path=path):
                r = self.call(method, path, signed=False)
                self.assertEqual(r.status, 404, path)
                r.read()
        self.assertIsNone(self.gw.store.one("SELECT 1 FROM sessions LIMIT 1"))

    def test_the_kill_switch_stops_the_demo(self) -> None:
        _events(self.call("POST", "/v1/sessions", NEW))
        proc = self.gw.demo.current.proc
        self.gw.set_kill(True)
        proc.wait(10)
        self.assertEqual(self.call("POST", "/v1/sessions", NEW).status, 503)


class DemoConfigTests(unittest.TestCase):
    def test_demo_needs_the_broker_dm_with_tools_and_not_the_opendm_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            self.assertIsNotNone(config_from_dict(raw_config(tmp)).demo)
            for over in ({"dm_enabled": False, "dm_tools": False}, {"dm_tools": False}, {"narrator": "offline"},
                         {"opendm": {"upstream_url": "http://127.0.0.1:9", "platform_secret_file": "/x"}}):
                with self.subTest(over=over), self.assertRaises(ConfigError):
                    config_from_dict(raw_config(tmp, **over))
            raw = raw_config(tmp)
            raw["demo"]["signing_key"] = "x" * 40  # a key in the config: refused, it lives in secret_file
            with self.assertRaises(ConfigError):
                config_from_dict(raw)
            raw = raw_config(tmp)
            del raw["demo"]["outbox"]
            with self.assertRaises(ConfigError):
                config_from_dict(raw)
            self.assertIsNone(config_from_dict({k: v for k, v in raw_config(tmp).items() if k != "demo"}).demo)


if __name__ == "__main__":
    unittest.main()
