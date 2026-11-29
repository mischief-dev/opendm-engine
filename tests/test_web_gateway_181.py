"""#181: `bin/srd-web --gateway`, the hosted-playtest child mode (gateway contract v1, with #182).

Local use is unchanged; the other web suites cover it. In gateway mode, srd-web still binds 127.0.0.1 only.
- The gateway's public origin joins the Host/Origin allowlist.
- The bearer comes from SRD_WEB_TOKEN, is injected by the gateway, and is never printed.
- An LLM run first gets a run pass from the broker. Offline runs never call it.
- Traces land at `<trace-dir>/<run_id>.trace.json` or `offline-<n>.trace.json`.
- A 402 locks the run in the UI.
"""

from __future__ import annotations

import argparse
import http.client
import http.server
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from srd2024.arena.agents import ProviderUnavailable
from srd2024.arena.gateway_child import (
    RUN_BEARER_ENV,
    BrokerClient,
    BrokerError,
    BrokerRefused,
    check_gateway_spec,
    is_llm_spec,
)
from srd2024.arena.web_server import (
    TabletopConfig,
    TabletopServer,
    TabletopSession,
    build_parser,
    config_from_args,
    normalize_public_origin,
)
from srd2024.engine.store import RulesStore
from tests.helpers import REPO_ROOT

TOKEN = "t" * 40
CHILD_KEY = "k" * 24
RUN_ID = "r_" + "A" * 22
BEARER = "b" * 32
ORIGIN = "https://play.example"


def _args(*argv: str) -> argparse.Namespace:
    return build_parser().parse_args(list(argv))


class TestPublicOrigin(unittest.TestCase):
    def test_normalizes_a_bare_https_origin(self) -> None:
        self.assertEqual(normalize_public_origin("https://Play.Example"), ("https://play.example", "play.example"))
        self.assertEqual(normalize_public_origin("https://play.example:443"), ("https://play.example", "play.example"))
        self.assertEqual(normalize_public_origin("https://play.example:8443"), ("https://play.example:8443", "play.example:8443"))
        self.assertEqual(normalize_public_origin("https://play.example/")[0], "https://play.example")

    def test_refuses_anything_but_a_bare_https_origin(self) -> None:
        for bad in ("http://play.example", "https://play.example/x", "https://play.example?a=1", "https://u:p@play.example",
                    "https://play.example#f", " https://play.example", "https://", "https://pla y.example", "ftp://x",
                    "https://play.example:99999", "https://a..b"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_public_origin(bad)


class TestGatewayArgs(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.base = ["--gateway", "--public-origin", ORIGIN, "--trace-dir", str(self.d / "traces"), "--save", str(self.d / "save.json")]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_gateway_config(self) -> None:
        cfg = config_from_args(_args(*self.base))
        self.assertTrue(cfg.gateway)
        self.assertEqual(cfg.public_origin, ORIGIN)
        self.assertEqual(cfg.trace_dir, self.d / "traces")
        self.assertTrue(cfg.builder_mode)

    def test_gateway_flags_need_each_other(self) -> None:
        with self.assertRaisesRegex(ValueError, "needs --gateway"):
            config_from_args(_args("--public-origin", ORIGIN))
        with self.assertRaisesRegex(ValueError, "needs --gateway"):
            config_from_args(_args("--trace-dir", str(self.d)))
        with self.assertRaisesRegex(ValueError, "--public-origin"):
            config_from_args(_args("--gateway", "--trace-dir", str(self.d), "--save", str(self.d / "s.json")))
        with self.assertRaisesRegex(ValueError, "--trace-dir"):
            config_from_args(_args("--gateway", "--public-origin", ORIGIN, "--save", str(self.d / "s.json")))
        with self.assertRaisesRegex(ValueError, "--save"):
            config_from_args(_args("--gateway", "--public-origin", ORIGIN, "--trace-dir", str(self.d)))

    def test_gateway_refuses_its_own_llm_access_and_free_paths(self) -> None:
        for extra in (["--out-trace", str(self.d / "t.json")], ["--api-base", "https://x.example"],
                      ["--api-key-env", "K"], ["--nl-driver", "openai-compat:m"], ["--save-build", str(self.d / "b.json")],
                      ["--party-agent", "anthropic:m"], ["--enemy-agent", "xai:m"], ["--seat", "pc-1=gemini:m"]):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                config_from_args(_args(*self.base, *extra))
        cfg = config_from_args(_args(*self.base, "--enemy-agent", "openai-compat:any-model"))
        self.assertEqual(cfg.enemy_agent, "openai-compat:any-model")

    def test_resume_and_save_to_the_same_checkpoint_needs_no_force(self) -> None:
        save = self.d / "save.json"
        save.write_text("{}", encoding="utf-8")
        with mock.patch("srd2024.arena.web_server.load_session_checkpoint", return_value={}):
            cfg = config_from_args(_args(*self.base, "--resume", str(save)))
        self.assertEqual(cfg.resume_path, save)
        with self.assertRaises(FileExistsError):  # an existing --save that is not the resumed file still needs --force
            config_from_args(_args(*self.base))
        with mock.patch("srd2024.arena.web_server.load_session_checkpoint", return_value={}), self.assertRaises(FileExistsError):
            config_from_args(_args("--save", str(save), "--resume", str(save), "goblin-ambush"))  # local mode unchanged

    def test_llm_spec_detection(self) -> None:
        self.assertTrue(is_llm_spec("openai-compat:m"))
        self.assertTrue(is_llm_spec(" Anthropic:m"))
        self.assertFalse(is_llm_spec("heuristic-tactical"))
        self.assertFalse(is_llm_spec(None))
        check_gateway_spec("openai-compat:m", "x")
        check_gateway_spec("greedy", "x")
        with self.assertRaises(ValueError):
            check_gateway_spec("claude-code:m", "x")


class _GatewayLive:
    def __init__(self, config: TabletopConfig, rules: RulesStore, *, token: str | None = TOKEN, origin: str | None = ORIGIN) -> None:
        self.session = TabletopSession(config, rules=rules)
        self.server = TabletopServer(self.session, port=0, token=token, public_origin=origin)
        self.port = self.server.port
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self) -> None:
        self.session.shutdown()
        self.server.shutdown()
        self.server.server_close()

    def req(self, method: str, path: str, headers: dict[str, str], body: bytes | None = None) -> tuple[int, Any]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for k, v in headers.items():
            conn.putheader(k, v)
        if body is not None:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders()
        if body is not None:
            conn.send(body)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        try:
            return resp.status, json.loads(data.decode() or "null")
        except ValueError:
            return resp.status, data


class TestGatewayServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def setUp(self) -> None:
        self.live = _GatewayLive(TabletopConfig(builder_mode=True, gateway=True, public_origin=ORIGIN), self.rules)

    def tearDown(self) -> None:
        self.live.close()

    def test_needs_a_gateway_token(self) -> None:
        for bad in (None, "short", "x" * 31, "bad token " * 5):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                TabletopServer(TabletopSession(TabletopConfig(builder_mode=True), rules=self.rules), port=0, token=bad, public_origin=ORIGIN)

    def test_public_host_and_origin_are_accepted_with_the_injected_token(self) -> None:
        auth = {"Authorization": f"Bearer {TOKEN}"}
        status, body = self.live.req("GET", "/api/state", {"Host": "play.example", "Origin": ORIGIN, "Sec-Fetch-Site": "same-origin", **auth})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["gateway"], {"lock": None})
        self.assertEqual(self.live.req("GET", "/api/state", {"Host": "PLAY.example", **auth})[0], 200)
        self.assertEqual(self.live.req("GET", "/api/state", {"Host": f"127.0.0.1:{self.live.port}", **auth})[0], 200)
        self.assertEqual(self.live.req("GET", "/", {"Host": "play.example"})[0], 200)

    def test_other_hosts_origins_and_missing_tokens_are_refused(self) -> None:
        auth = {"Authorization": f"Bearer {TOKEN}"}
        self.assertEqual(self.live.req("GET", "/api/state", {"Host": "evil.example", **auth})[0], 403)
        self.assertEqual(self.live.req("GET", "/api/state", {"Host": "play.example", "Origin": "https://evil.example", **auth})[0], 403)
        self.assertEqual(self.live.req("GET", "/api/state", {"Host": "play.example", "Origin": "http://play.example", **auth})[0], 403)
        self.assertEqual(self.live.req("GET", "/api/state", {"Host": "play.example", "Sec-Fetch-Site": "cross-site", **auth})[0], 403)
        self.assertEqual(self.live.req("GET", "/api/state", {"Host": "play.example"})[0], 401)
        self.assertEqual(self.live.req("GET", "/api/state", {"Host": "play.example", "Authorization": "Bearer " + "x" * 40})[0], 403)
        self.assertEqual(
            self.live.req("POST", "/api/start", {"Host": "play.example", "Content-Type": "application/json", **auth}, b"{}")[0],
            403,
            "a POST still needs the Origin",
        )

    def test_healthz_needs_no_token_but_checks_host(self) -> None:
        self.assertEqual(self.live.req("GET", "/healthz", {"Host": f"127.0.0.1:{self.live.port}"}), (200, {"ok": True}))
        self.assertEqual(self.live.req("GET", "/healthz", {"Host": "evil.example"})[0], 403)

    def test_security_headers_are_unchanged(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.live.port, timeout=30)
        conn.request("GET", "/", headers={"Host": "play.example"})
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertIn("connect-src 'self'", resp.getheader("Content-Security-Policy") or "")
        self.assertEqual(resp.getheader("X-Frame-Options"), "DENY")


class TestLocalModeUnchanged(unittest.TestCase):
    def test_local_server_has_no_healthz_and_refuses_a_public_host(self) -> None:
        rules = RulesStore()
        live = _GatewayLive(TabletopConfig(builder_mode=True), rules, token=None, origin=None)
        try:
            self.assertEqual(live.req("GET", "/healthz", {"Host": f"127.0.0.1:{live.port}"})[0], 404)
            self.assertEqual(live.req("GET", "/", {"Host": "play.example"})[0], 403)
            auth = {"Authorization": f"Bearer {live.server.token}"}
            status, body = live.req("GET", "/api/state", {"Host": f"127.0.0.1:{live.port}", **auth})
            self.assertEqual(status, 200)
            self.assertIsNone(body["gateway"])
        finally:
            live.close()


class _FakeBroker:
    def __init__(self, *, refuse: tuple[int, str] | None = None) -> None:
        self.refuse = refuse
        self.opened: list[tuple[str, dict[str, str]]] = []
        self.ended: list[tuple[str, dict[str, Any]]] = []

    def open_run(self, kind: str, seats: dict[str, str]) -> dict[str, Any]:
        self.opened.append((kind, seats))
        if self.refuse:
            raise BrokerRefused(*self.refuse)
        return {"run_id": RUN_ID, "run_bearer": BEARER, "base_url": "http://127.0.0.1:9/broker/v1", "model": "m"}

    def end_run(self, run_id: str, body: dict[str, Any]) -> None:
        self.ended.append((run_id, body))


class TestGatewayRuns(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.traces = Path(self.tmp.name) / "traces"

    def tearDown(self) -> None:
        self.tmp.cleanup()
        os.environ.pop(RUN_BEARER_ENV, None)

    def _session(self, broker: _FakeBroker, **kw: Any) -> TabletopSession:
        cfg = TabletopConfig(scenario="goblin-ambush", play_as="pc-bram", gateway=True, public_origin=ORIGIN, trace_dir=self.traces, **kw)
        return TabletopSession(cfg, rules=self.rules, broker=broker)

    def _body(self, session: TabletopSession, outcome: str = "finished", exc: BaseException | None = None) -> list[dict[str, Any]]:
        seen: list[dict[str, Any]] = []

        def fake_body() -> None:
            seen.append({"api_base": session.config.api_base, "key_env": session.config.api_key_env,
                         "bearer": os.environ.get(RUN_BEARER_ENV)})
            if outcome == "finished":
                session._write_trace({"kind": "match", "actions": []})
                session.status = "finished"
            elif outcome == "paused":
                session.status = "paused"
            else:
                session._last_exc = exc
                session.status = "error"

        session._run_body = fake_body  # type: ignore[method-assign]
        return seen

    def test_offline_run_never_calls_the_broker(self) -> None:
        broker = _FakeBroker()
        s = self._session(broker)
        self._body(s)
        s._run()
        s._run()
        self.assertEqual(broker.opened, [])
        self.assertEqual(sorted(p.name for p in self.traces.iterdir()), ["offline-1.trace.json", "offline-2.trace.json"])

    def test_llm_run_gets_a_pass_and_reports_its_end(self) -> None:
        broker = _FakeBroker()
        s = self._session(broker, enemy_agent="openai-compat:m")
        seen = self._body(s)
        s._run()
        self.assertEqual(broker.opened, [("encounter", {"enemy": "openai-compat:m"})])
        self.assertEqual(seen, [{"api_base": "http://127.0.0.1:9/broker/v1", "key_env": RUN_BEARER_ENV, "bearer": BEARER}])
        self.assertNotIn(RUN_BEARER_ENV, os.environ, "the bearer leaves the environment when the run ends")
        self.assertEqual((s.config.api_base, s.config.api_key_env), (None, None))
        self.assertTrue((self.traces / f"{RUN_ID}.trace.json").is_file())
        self.assertEqual(broker.ended, [(RUN_ID, {"outcome": "finished", "trace_file": f"{RUN_ID}.trace.json"})])

    def test_refused_run_locks_and_never_starts(self) -> None:
        broker = _FakeBroker(refuse=(402, "feedback_required"))
        s = self._session(broker, enemy_agent="openai-compat:m")
        seen = self._body(s)
        s._run()
        self.assertEqual(seen, [])
        self.assertEqual(s.status, "error")
        self.assertEqual(s.gateway_lock, {"status": 402, "reason": "feedback_required"})
        self.assertIn("feedback", s.error or "")
        self.assertEqual(s.snapshot()["gateway"], {"lock": {"status": 402, "reason": "feedback_required"}})
        self.assertEqual(broker.ended, [])

    def test_mid_run_cap_ends_the_run_cleanly(self) -> None:
        broker = _FakeBroker()
        s = self._session(broker, enemy_agent="openai-compat:m")
        self._body(s, outcome="error", exc=ProviderUnavailable("out_of_credits", "HTTP 402"))
        s._run()
        self.assertEqual(broker.ended, [(RUN_ID, {"outcome": "aborted", "reason": "cap_reached"})])
        self.assertIn("budget", s.error or "")
        self.assertEqual(list(self.traces.glob("*.json")) if self.traces.exists() else [], [])

    def test_paused_run_keeps_its_pass_for_resume(self) -> None:
        broker = _FakeBroker()
        s = self._session(broker, enemy_agent="openai-compat:m")
        self._body(s, outcome="paused")
        s._run()
        self.assertEqual(broker.ended, [])
        s._resume_from = Path(self.tmp.name) / "save.json"
        self._body(s, outcome="finished")
        s._run()
        self.assertEqual(len(broker.opened), 1, "resuming continues the same run")
        self.assertEqual(broker.ended[-1][1]["outcome"], "finished")

    def test_a_fresh_run_abandons_a_paused_pass(self) -> None:
        broker = _FakeBroker()
        s = self._session(broker, enemy_agent="openai-compat:m")
        self._body(s, outcome="paused")
        s._run()
        self._body(s, outcome="finished")
        s._run()  # Play again, not Resume
        self.assertEqual(len(broker.opened), 2)
        self.assertEqual(broker.ended[0], (RUN_ID, {"outcome": "abandoned"}))


class _BrokerHandler(http.server.BaseHTTPRequestHandler):
    reply: tuple[int, Any] = (200, {})
    seen: list[dict[str, Any]] = []

    def log_message(self, *a: Any) -> None:
        return

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        type(self).seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": json.loads(body)})
        status, payload = type(self).reply
        if status == 302:
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/elsewhere")
            self.end_headers()
            return
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TestBrokerClient(unittest.TestCase):
    def setUp(self) -> None:
        _BrokerHandler.seen = []
        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), _BrokerHandler)
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/broker"
        self.client = BrokerClient(self.url, CHILD_KEY, timeout_s=5)

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def test_open_and_end_a_run(self) -> None:
        _BrokerHandler.reply = (200, {"run_id": RUN_ID, "run_bearer": BEARER, "model": "m", "base_url": self.url + "/v1/",
                                      "budget_usd": 0.5, "expires_at": "2026-11-29T05:00:00Z"})
        grant = self.client.open_run("encounter", {"enemy": "openai-compat:m"})
        self.assertEqual((grant["run_id"], grant["run_bearer"], grant["base_url"]), (RUN_ID, BEARER, self.url + "/v1"))
        self.client.end_run(RUN_ID, {"outcome": "finished"})
        self.assertEqual([s["path"] for s in _BrokerHandler.seen], ["/broker/runs", f"/broker/runs/{RUN_ID}/end"])
        self.assertTrue(all(s["auth"] == f"Bearer {CHILD_KEY}" for s in _BrokerHandler.seen))
        self.assertEqual(_BrokerHandler.seen[0]["body"], {"kind": "encounter", "seats": {"enemy": "openai-compat:m"}})

    def test_refusals_carry_a_safe_reason(self) -> None:
        for status, payload, want in ((402, {"reason": "feedback_required"}, "feedback_required"), (402, {}, "no_tokens"),
                                      (429, {"reason": "x" * 99}, "rate_limited"), (503, None, "paused")):
            _BrokerHandler.reply = (status, payload)
            with self.subTest(status=status), self.assertRaises(BrokerRefused) as ctx:
                self.client.open_run("encounter", {})
            self.assertEqual((ctx.exception.status, ctx.exception.reason), (status, want))

    def test_bad_grants_and_redirects_fail_without_leaking_secrets(self) -> None:
        good = {"run_id": RUN_ID, "run_bearer": BEARER, "base_url": self.url + "/v1"}
        for bad in ({**good, "run_id": "r_../../etc"}, {**good, "run_bearer": "short"}, {**good, "base_url": "http://evil.example/v1"},
                    {**good, "base_url": 5}, ["not", "an", "object"]):
            _BrokerHandler.reply = (200, bad)
            with self.subTest(bad=str(bad)[:40]), self.assertRaises(BrokerError) as ctx:
                self.client.open_run("encounter", {})
            self.assertNotIn(CHILD_KEY, str(ctx.exception))
            self.assertNotIn(BEARER, str(ctx.exception))
        _BrokerHandler.reply = (302, None)
        with self.assertRaises(BrokerError):
            self.client.open_run("encounter", {})
        self.client.end_run("../escape", {})  # a malformed run_id is never sent
        self.assertFalse(any("escape" in s["path"] for s in _BrokerHandler.seen))

    def test_client_config_is_checked(self) -> None:
        for url, key in (("", CHILD_KEY), ("http://evil.example/b", CHILD_KEY), (self.url, ""), (self.url, "short")):
            with self.subTest(url=url, key=len(key)), self.assertRaises(ValueError):
                BrokerClient(url, key)
        with self.assertRaises(BrokerError):
            BrokerClient("http://127.0.0.1:9/b", CHILD_KEY, timeout_s=1).open_run("encounter", {})


class TestGatewayProcess(unittest.TestCase):
    def test_child_prints_no_secret_answers_healthz_and_stops_on_sigterm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            import socket

            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            env = {"PATH": os.environ.get("PATH", ""), "HOME": tmp, "PYTHONPATH": str(REPO_ROOT / "src"),
                   "SRD_WEB_TOKEN": TOKEN, "SRD_BROKER_URL": "http://127.0.0.1:9/broker", "SRD_BROKER_CHILD_KEY": CHILD_KEY}
            if os.environ.get("SRD2024_RULES"):
                env["SRD2024_RULES"] = os.environ["SRD2024_RULES"]
            proc = subprocess.Popen(
                [sys.executable, str(REPO_ROOT / "bin" / "srd-web"), "--gateway", "--public-origin", ORIGIN, "--port", str(port),
                 "--trace-dir", f"{tmp}/traces", "--save", f"{tmp}/save.json"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                line = proc.stdout.readline() if proc.stdout else ""
                self.assertEqual(line.strip(), f"srd-web: gateway child on 127.0.0.1:{port} for {ORIGIN}")
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", "/healthz", headers={"Host": f"127.0.0.1:{port}"})
                self.assertEqual(conn.getresponse().status, 200)
                conn.close()
                start = time.monotonic()
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=10)
                self.assertLess(time.monotonic() - start, 5.0)
                self.assertEqual(proc.returncode, 0, err)
                for secret in (TOKEN, CHILD_KEY):
                    self.assertNotIn(secret, line + out + err)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()

    def test_child_refuses_to_start_without_its_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"PATH": os.environ.get("PATH", ""), "HOME": tmp, "PYTHONPATH": str(REPO_ROOT / "src")}
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "bin" / "srd-web"), "--gateway", "--public-origin", ORIGIN,
                 "--trace-dir", f"{tmp}/traces", "--save", f"{tmp}/save.json"],
                env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("SRD_WEB_TOKEN", proc.stderr)


if __name__ == "__main__":
    unittest.main()
