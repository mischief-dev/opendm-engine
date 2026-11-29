"""Integration tests for AI DM / Narrator across CLI, sessions, dungeons, and bin/srd-web."""

from __future__ import annotations

import http.client
import io
import json
import re
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock
import tempfile

from srd2024.arena.dungeon import replay_dungeon, run_interactive_dungeon
from srd2024.arena.narrator import LLMNarrator, OfflineNarrator
from srd2024.arena.runner import replay_match
from srd2024.arena.session import run_interactive_session
from srd2024.arena.web_server import (
    TabletopConfig,
    TabletopServer,
    TabletopSession,
    build_narrator,
    build_parser,
    config_from_args,
    main as web_main,
)
from srd2024.engine.store import RulesStore
from srd2024.runtime.arena_bridge import main_arena


def _make_fake_secret() -> str:
    return "".join(["sk", "-", "ant", "-", "narrationSecret9876543210ABCDEF"])


def _start_server(session: TabletopSession) -> tuple[TabletopServer, threading.Thread]:
    server = TabletopServer(session, port=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return server, thread


def _stop_server(server: TabletopServer, thread: threading.Thread, session: TabletopSession) -> None:
    session.shutdown()
    server.shutdown()
    server.server_close()
    thread.join(timeout=2.0)


def _req(
    server: TabletopServer,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    auth: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    headers: dict[str, str] = {"Host": f"127.0.0.1:{server.port}"}
    if auth:
        headers["Authorization"] = f"Bearer {server.token}"
    raw = b""
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(raw))
        headers["Origin"] = f"http://127.0.0.1:{server.port}"
    elif method == "POST":
        headers["Origin"] = f"http://127.0.0.1:{server.port}"
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = "2"
        raw = b"{}"
    try:
        conn.request(method, path, body=raw if method == "POST" else None, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


class TestNarratorDigestAndReplayParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def test_single_encounter_digest_and_replay_parity(self) -> None:
        base_out: list[str] = []
        base = run_interactive_session(
            "goblin-ambush",
            rules=self.rules,
            seat_overrides=["pc-bram=heuristic-tactical"],
            seed=42,
            max_rounds=6,
            output_fn=base_out.append,
        )

        narr_out: list[str] = []
        narrated = run_interactive_session(
            "goblin-ambush",
            rules=self.rules,
            seat_overrides=["pc-bram=heuristic-tactical"],
            seed=42,
            max_rounds=6,
            output_fn=narr_out.append,
            narrator=OfflineNarrator(style="classic"),
        )

        self.assertEqual(base["digest"], narrated["digest"])
        self.assertTrue(any(line.startswith("[DM] ") for line in narr_out))
        rep = replay_match(narrated, self.rules)
        self.assertTrue(rep["deterministic_match"], rep.get("diffs"))

    def test_dungeon_digest_and_replay_parity(self) -> None:
        base_out: list[str] = []
        base = run_interactive_dungeon(
            "ashfall-keep",
            rules=self.rules,
            seat_overrides=["pc-aldric=heuristic-tactical"],
            seed=42,
            input_fn=lambda _prompt: "y",
            output_fn=base_out.append,
        )

        narr_out: list[str] = []
        entries: list[dict[str, Any]] = []
        narrated = run_interactive_dungeon(
            "ashfall-keep",
            rules=self.rules,
            seat_overrides=["pc-aldric=heuristic-tactical"],
            seed=42,
            input_fn=lambda _prompt: "y",
            output_fn=narr_out.append,
            narrator=OfflineNarrator(style="cinematic"),
            narrator_callback=entries.append,
        )

        self.assertEqual(base["digest"], narrated["digest"])
        kinds = {e["kind"] for e in entries}
        self.assertIn("scene", kinds)
        self.assertIn("action", kinds)
        self.assertIn("finish", kinds)
        rep = replay_dungeon(narrated, self.rules)
        self.assertTrue(rep["deterministic_match"], rep.get("diffs"))


class TestNarratorCLI(unittest.TestCase):
    def test_play_cli_emits_dm_lines_and_keeps_json_stdout_pure(self) -> None:
        for style in ("classic", "terse", "cinematic"):
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = main_arena(
                    [
                        "play",
                        "goblin-ambush",
                        "--seat",
                        "pc-bram=heuristic-tactical",
                        "--seed",
                        "42",
                        "--max-rounds",
                        "4",
                        "--narrator",
                        "offline",
                        "--dm-style",
                        style,
                        "--format",
                        "json",
                    ]
                )
            self.assertEqual(rc, 0, f"style={style} stderr={err_buf.getvalue()}")
            payload = json.loads(out_buf.getvalue())
            self.assertIn("digest", payload)
            self.assertIn("[DM] ", err_buf.getvalue())

    def test_dungeon_play_cli_with_offline_narrator(self) -> None:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with (
            mock.patch("sys.stdin", io.StringIO("y\ny\ny\n")),
            redirect_stdout(out_buf),
            redirect_stderr(err_buf),
        ):
            rc = main_arena(
                [
                    "dungeon-play",
                    "ashfall-keep",
                    "--seat",
                    "pc-aldric=heuristic-tactical",
                    "--seed",
                    "42",
                    "--narrator",
                    "offline",
                    "--dm-style",
                    "terse",
                    "--format",
                    "json",
                ]
            )
        self.assertEqual(rc, 0, err_buf.getvalue())
        payload = json.loads(out_buf.getvalue())
        self.assertEqual(payload.get("kind"), "dungeon_trace")
        self.assertIn("[DM] ", err_buf.getvalue())

    def test_invalid_narrator_and_dm_style_exit_code_2(self) -> None:
        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            rc = main_arena(
                [
                    "play",
                    "goblin-ambush",
                    "--narrator",
                    "random",
                ]
            )
        self.assertEqual(rc, 2)

        with self.assertRaises(SystemExit) as ctx_arena:
            with redirect_stderr(io.StringIO()):
                main_arena(["play", "goblin-ambush", "--dm-style", "bardic"])
        self.assertEqual(ctx_arena.exception.code, 2)

        with redirect_stderr(io.StringIO()):
            rc_web = web_main(["goblin-ambush", "--narrator", "greedy"])
        self.assertEqual(rc_web, 2)

        with self.assertRaises(SystemExit) as ctx_web:
            with redirect_stderr(io.StringIO()):
                web_main(["goblin-ambush", "--dm-style", "bardic"])
        self.assertEqual(ctx_web.exception.code, 2)


class TestWebNarratorIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def test_static_narrator_view_js_headers(self) -> None:
        session = TabletopSession(TabletopConfig(scenario="goblin-ambush"), rules=self.rules)
        server, thread = _start_server(session)
        try:
            status, headers, body = _req(server, "GET", "/narrator-view.js", auth=False)
            self.assertEqual(status, 200)
            self.assertIn("default-src 'none'", headers.get("content-security-policy", ""))
            self.assertEqual(headers.get("x-content-type-options"), "nosniff")
            self.assertIn(b"createChroniclePanel", body)
        finally:
            _stop_server(server, thread, session)

    def test_web_narrator_disabled_contract(self) -> None:
        session = TabletopSession(TabletopConfig(scenario="goblin-ambush"), rules=self.rules)
        server, thread = _start_server(session)
        try:
            status, _, raw = _req(server, "GET", "/api/state")
            self.assertEqual(status, 200)
            st = json.loads(raw.decode("utf-8"))
            self.assertFalse(st["features"]["narrator"])
            self.assertIsNone(st["dm_style"])
            self.assertEqual(st["narration"], [])
            self.assertEqual(st["narration_next"], 0)
            self.assertFalse(st["narration_pending"])
        finally:
            _stop_server(server, thread, session)

    def test_web_narrator_offline_incremental_and_security(self) -> None:
        cfg = TabletopConfig(
            scenario="goblin-ambush",
            play_as="pc-bram",
            seed=42,
            narrator_spec="offline",
            dm_style="cinematic",
        )
        session = TabletopSession(cfg, rules=self.rules)
        server, thread = _start_server(session)
        try:
            # Invalid narration_since -> 400
            bad_status, _, _ = _req(server, "GET", "/api/state?narration_since=-1")
            self.assertEqual(bad_status, 400)
            bad_status2, _, _ = _req(server, "GET", "/api/state?narration_since=abc")
            self.assertEqual(bad_status2, 400)

            # Browser cannot configure narrator or api_base via /api/start
            refused, _, _ = _req(server, "POST", "/api/start", body={"narrator": "offline"})
            self.assertEqual(refused, 400)
            refused2, _, _ = _req(server, "POST", "/api/start", body={"api_base": "http://127.0.0.1:9999"})
            self.assertEqual(refused2, 400)

            # Start session
            st_code, _, raw = _req(server, "POST", "/api/start", body={})
            self.assertEqual(st_code, 200)
            started = json.loads(raw.decode("utf-8"))["state"]
            self.assertTrue(started["features"]["narrator"])
            self.assertEqual(started["dm_style"], "cinematic")
            self.assertFalse(started["narration_pending"])
            self.assertGreaterEqual(len(started["narration"]), 1)
            self.assertEqual(started["narration"][0]["kind"], "scene")
            self.assertEqual(started["narration"][0]["source"], "offline")

            # Incremental fetch returns no duplicates
            cursor = started["narration_next"]
            st_code2, _, raw2 = _req(server, "GET", f"/api/state?narration_since={cursor}")
            self.assertEqual(st_code2, 200)
            polled = json.loads(raw2.decode("utf-8"))
            self.assertEqual(polled["narration"], [])
            self.assertEqual(polled["narration_next"], cursor)

            # Browser cannot pass narrator/api_base to /api/action
            act_refused, _, _ = _req(
                server,
                "POST",
                "/api/action",
                body={"kind": "end_turn", "narrator": "offline", "decision": started["decision"]},
            )
            self.assertEqual(act_refused, 400)

            # Submit a real action and verify narration never leaks enemy exact AC/HP
            if started["status"] == "awaiting_input":
                act_code, _, act_raw = _req(
                    server,
                    "POST",
                    "/api/action",
                    body={"kind": "end_turn", "decision": started["decision"]},
                )
                self.assertEqual(act_code, 200)
                after = json.loads(act_raw.decode("utf-8"))["state"]
                for entry in started["narration"] + after["narration"]:
                    self.assertNotRegex(entry["text"], re.compile(r"\bvs\s+AC\s+\d+\b", re.I))
                    self.assertNotRegex(entry["text"], re.compile(r"\bAC\s+\d+\b"))
        finally:
            _stop_server(server, thread, session)

    def test_non_blocking_llm_narrator_fallback_and_restart_epoch_fencing(self) -> None:
        fake_secret = _make_fake_secret()
        calls = 0

        def slow_failing_transport(
            _url: str,
            _headers: dict[str, str],
            _payload: dict[str, Any],
            _timeout_s: float,
        ) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            time.sleep(0.15)
            raise TimeoutError(f"upstream timeout leaked {fake_secret}")

        llm_narrator = LLMNarrator(
            "openai-compat:narrator-test",
            style="classic",
            api_base="http://127.0.0.1:1/v1",
            api_key=fake_secret,
            timeout_s=1.0,
            http_transport=slow_failing_transport,
        )
        cfg = TabletopConfig(
            scenario="goblin-ambush",
            seat_overrides=["pc-bram=heuristic-tactical"],
            seed=42,
            max_rounds=2,
            dm_style="classic",
        )
        session = TabletopSession(cfg, rules=self.rules, narrator=llm_narrator)
        server, thread = _start_server(session)
        try:
            t0 = time.monotonic()
            st_code, _, raw = _req(server, "POST", "/api/start", body={})
            elapsed = time.monotonic() - t0
            self.assertEqual(st_code, 200)
            # Combat finished without blocking on the slow LLM transport.
            st = json.loads(raw.decode("utf-8"))["state"]
            self.assertTrue(st["features"]["narrator"])
            self.assertIn(st["status"], ("finished", "running"))
            # /api/state stays responsive even while narration is pending
            t_poll = time.monotonic()
            poll_code, _, poll_raw = _req(server, "GET", "/api/state")
            self.assertEqual(poll_code, 200)
            self.assertLess(time.monotonic() - t_poll, 1.0)
            _ = elapsed

            # Wait briefly for at least one fallback entry to arrive
            deadline = time.monotonic() + 3.0
            got_entries: list[dict[str, Any]] = []
            while time.monotonic() < deadline:
                _, _, p_raw = _req(server, "GET", "/api/state")
                p_state = json.loads(p_raw.decode("utf-8"))
                got_entries = p_state["narration"]
                if got_entries:
                    break
                time.sleep(0.05)
            self.assertGreaterEqual(len(got_entries), 1)
            for entry in got_entries:
                self.assertEqual(entry["source"], "offline")
                self.assertNotIn(fake_secret, entry["text"])

            # Wait for match to finish if still running, then restart and confirm epoch fencing works cleanly
            end_deadline = time.monotonic() + 5.0
            while time.monotonic() < end_deadline:
                _, _, s_raw = _req(server, "GET", "/api/state")
                if json.loads(s_raw.decode("utf-8"))["status"] == "finished":
                    break
                time.sleep(0.05)

            rst_code, _, rst_raw = _req(server, "POST", "/api/restart", body={})
            self.assertEqual(rst_code, 200)
            rst_state = json.loads(rst_raw.decode("utf-8"))["state"]
            self.assertTrue(rst_state["features"]["narrator"])
            self.assertGreaterEqual(calls, 1)
        finally:
            _stop_server(server, thread, session)

    def test_secret_scrubbing_in_web_narration(self) -> None:
        fake_secret = _make_fake_secret()

        class _LeakyNarrator:
            style = "classic"
            source = "offline"
            last_source = "offline"

            def narrate_scene(self, _ctx: dict[str, Any]) -> str:
                return f"The shadows whisper token {fake_secret} in the dark."

            def narrate_action(self, _act: dict[str, Any], _ctx: dict[str, Any]) -> str | None:
                return None

            def narrate_short_rest(self, _rest: dict[str, Any], _ctx: dict[str, Any]) -> str:
                return ""

            def narrate_finish(self, _res: dict[str, Any], _ctx: dict[str, Any]) -> str:
                return f"Victory sealed with Bearer {fake_secret}."

        cfg = TabletopConfig(
            scenario="goblin-ambush",
            seat_overrides=["pc-bram=heuristic-tactical"],
            seed=42,
            max_rounds=2,
            dm_style="classic",
        )
        session = TabletopSession(cfg, rules=self.rules, narrator=_LeakyNarrator())
        server, thread = _start_server(session)
        try:
            st_code, _, raw = _req(server, "POST", "/api/start", body={})
            self.assertEqual(st_code, 200)
            st = json.loads(raw.decode("utf-8"))["state"]
            self.assertGreaterEqual(len(st["narration"]), 1)
            combined = " ".join(e["text"] for e in st["narration"])
            self.assertNotIn(fake_secret, combined)
            self.assertIn("[REDACTED]", combined)
        finally:
            _stop_server(server, thread, session)

    def test_gateway_refuses_live_narrator_but_allows_absent_and_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace_dir = Path(tmp) / "traces"
            save_path = Path(tmp) / "save.json"
            base_argv = [
                "goblin-ambush",
                "--gateway",
                "--public-origin",
                "https://play.example.com",
                "--trace-dir",
                str(trace_dir),
                "--save",
                str(save_path),
            ]
            # Absent narrator is allowed
            cfg_none = config_from_args(build_parser().parse_args(base_argv))
            self.assertIsNone(cfg_none.narrator_spec)
            self.assertIsNone(build_narrator(cfg_none))

            # Offline narrator is allowed
            cfg_off = config_from_args(build_parser().parse_args(base_argv + ["--narrator", "offline"]))
            self.assertEqual(cfg_off.narrator_spec, "offline")
            self.assertIsInstance(build_narrator(cfg_off), OfflineNarrator)

            # Any live narrator spec is refused in both CLI parsing and direct TabletopConfig
            for live_spec in (
                "openai:gpt-5",
                "anthropic:claude-sonnet-4-6",
                "xai:grok-4.7",
                "gemini:gemini-2.5-flash",
                "openai-compat:local-model",
                "typesafe:jev-1.14.0",
            ):
                with self.assertRaises(ValueError, msg=f"CLI should refuse --gateway --narrator {live_spec}"):
                    config_from_args(build_parser().parse_args(base_argv + ["--narrator", live_spec]))
                with self.assertRaises(ValueError, msg=f"build_narrator should refuse gateway + {live_spec}"):
                    build_narrator(
                        TabletopConfig(
                            scenario="goblin-ambush",
                            gateway=True,
                            public_origin="https://play.example.com",
                            trace_dir=trace_dir,
                            save_path=save_path,
                            narrator_spec=live_spec,
                        )
                    )


if __name__ == "__main__":
    unittest.main()
