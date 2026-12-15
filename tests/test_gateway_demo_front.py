"""CoS 4935 D2/D2b: the opendm.dev demo front and its limit backstop.

Acceptance: unsigned or replayed requests get 401; the first SSE byte within 1 s; a 5 s wall
clock gets ``limit`` and the session process is SIGTERMed; its outbox exists; later requests
get 503; a restart after the deadline stays dead."""

from __future__ import annotations

import http.client
import json
import os
import secrets
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from srd2024.gateway.demo_front import MAX_BODY, DemoFront, Verifier, make_server, redact, sign
from srd2024.gateway.demo_limits import RunState

FAKE = Path(__file__).resolve().parent / "fixtures" / "demo_fake_child.py"
SECRET = b"k" * 32


class _Rig:
    def __init__(self, tmp: Path, *, run_s: float = 600, cap: int = 3, spend=None, extra_argv=(),
                 child_env=None, lane_env=None) -> None:
        self.tmp = tmp
        self.logged: list[str] = []
        self.run = RunState(tmp / "run.json", deadline_epoch=time.time() + run_s, session_cap=cap)
        self.front = DemoFront(verifier=Verifier(SECRET), run=self.run,
                               child_argv=[sys.executable, str(FAKE), *extra_argv],
                               save_dir=tmp, outbox=tmp / "outbox", spend=spend, child_env=child_env,
                               log=self.logged.append, lane_env=lane_env)
        self.srv = make_server(self.front)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]

    def close(self) -> None:
        s = self.front.current
        if s is not None and s.proc.poll() is None:
            s.proc.kill()
        self.srv.shutdown()

    def headers(self, method: str, path: str, body: bytes, principal: str = "p1", nonce: str | None = None,
                ts: int | None = None) -> dict[str, str]:
        ts_s, n = str(ts or int(time.time())), nonce or secrets.token_hex(16)
        return {"X-Demo-Principal": principal, "X-Demo-Timestamp": ts_s, "X-Demo-Nonce": n,
                "X-Demo-Signature": sign(SECRET, method, path, ts_s, n, principal, body),
                "Content-Type": "application/json"}

    def call(self, method: str, path: str, obj=None, headers=None, timeout: float = 30):
        body = json.dumps(obj).encode() if obj is not None else b""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        c.request(method, path, body=body, headers=headers if headers is not None else self.headers(method, path, body))
        return c.getresponse()


def _events(resp) -> list[dict]:
    out, cur = [], {}
    for raw in resp.read().decode().splitlines():
        if raw.startswith("event: "):
            cur["event"] = raw[7:]
        elif raw.startswith("data: "):
            cur["data"] = json.loads(raw[6:])
            out.append(cur)
            cur = {}
    return out


NEW = {"module": "lamplighters-vault", "character": "kaelen", "limit": {"limit_type": "turns", "limit_value": 5}}


class DemoFrontTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def rig(self, **kw) -> _Rig:
        r = _Rig(self.tmp, **kw)
        self.addCleanup(r.close)
        return r

    def test_unsigned_bad_stale_and_replayed_requests_get_401(self) -> None:
        r = self.rig()
        body = json.dumps(NEW).encode()
        self.assertEqual(r.call("POST", "/v1/sessions", NEW, headers={}).status, 401)
        bad = r.headers("POST", "/v1/sessions", body)
        bad["X-Demo-Signature"] = "0" * 64
        self.assertEqual(r.call("POST", "/v1/sessions", NEW, headers=bad).status, 401)
        stale = r.headers("POST", "/v1/sessions", body, ts=int(time.time()) - 3600)
        self.assertEqual(r.call("POST", "/v1/sessions", NEW, headers=stale).status, 401)
        h = r.headers("POST", "/v1/sessions", body)
        ok = r.call("POST", "/v1/sessions", NEW, headers=h)
        self.assertEqual(ok.status, 200)
        ok.read()
        self.assertEqual(r.call("POST", "/v1/sessions", NEW, headers=h).status, 401)  # the same nonce again

    def test_the_first_sse_byte_comes_within_a_second_and_events_pass_through(self) -> None:
        r = self.rig()
        t0 = time.monotonic()
        resp = r.call("POST", "/v1/sessions", NEW)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("Content-Type"), "text/event-stream")
        resp.read(1)
        self.assertLess(time.monotonic() - t0, 1.0)
        evs = _events(resp)
        self.assertEqual([e["event"] for e in evs], ["session"])
        sid = evs[0]["data"]["session_id"]
        turn = r.call("POST", f"/v1/sessions/{sid}/turns", {"input": "look"})
        self.assertEqual([e["event"] for e in _events(turn)], ["status", "text"])
        err = r.call("POST", f"/v1/sessions/{sid}/turns", {"input": "/report x"})
        self.assertEqual((err.status, json.loads(err.read())["error"]["code"]), (400, "command_not_available"))
        self.assertEqual(r.call("GET", f"/v1/sessions/{sid}/state").status, 200)

    def test_a_turn_streams_each_event_as_it_comes(self) -> None:
        # CoS 5298 (1): `status` reaches the client while the turn is still being played (the old
        # _stream held the whole turn back).
        r = self.rig()
        sid = _events(r.call("POST", "/v1/sessions", NEW))[0]["data"]["session_id"]
        t0 = time.monotonic()
        resp = r.call("POST", f"/v1/sessions/{sid}/turns", {"input": "pause, then look"})
        first_event_at = None
        while True:
            line = resp.fp.readline().decode()
            if not line:
                break
            if line.startswith("event: ") and first_event_at is None:
                first_event_at, first = time.monotonic() - t0, line[7:].strip()
        total = time.monotonic() - t0
        self.assertEqual(first, "status")
        self.assertLess(first_event_at, 1.0)
        self.assertGreaterEqual(total, 1.4)

    def test_a_session_process_that_dies_at_start_is_a_503_and_gives_the_unit_back(self) -> None:
        # CoS 5298 (2): it was a 200 with an empty stream, and the unit was spent.
        key = "ck_" + "Z" * 40
        r = self.rig(cap=1, extra_argv=["--die"], child_env=lambda sid: {"PATH": "/usr/bin:/bin",
                                                                         "SRD_BROKER_CHILD_KEY": key})
        resp = r.call("POST", "/v1/sessions", NEW)
        self.assertEqual((resp.status, json.loads(resp.read())["error"]["code"]), (503, "unavailable"))
        self.assertEqual(r.run.sessions, 0)
        self.assertEqual(json.loads((self.tmp / "run.json").read_text())["sessions"], 0)
        # (3) its stderr is in the log, redacted
        time.sleep(0.2)
        log = "\n".join(r.logged)
        self.assertIn("FileNotFoundError: campaign file not found", log)
        self.assertNotIn(key, log)
        self.assertNotIn("AIzaFAKE", log)
        self.assertIn("[redacted]", log)
        self.assertIn("session_cap unit returned", log)

    def test_after_a_failed_start_the_next_session_starts(self) -> None:
        r = self.rig(cap=1, extra_argv=["--die"])
        self.assertEqual(r.call("POST", "/v1/sessions", NEW).status, 503)
        r.front.child_argv = [sys.executable, str(FAKE)]
        self.assertEqual([e["event"] for e in _events(r.call("POST", "/v1/sessions", NEW))], ["session"])
        self.assertEqual(r.run.sessions, 1)

    def test_redact(self) -> None:
        self.assertEqual(redact("key ABCDEFGH12 here", ["ABCDEFGH12"]), "key [redacted] here")
        # Fake values, built at run time so the repo's own secret scan has nothing to match.
        fake_google = "AIza" + "Sy" + "A" * 4 + "1234567890123456789012"
        for line in ("api_" + "key=" + fake_google, "Authorization: Bearer abc.def.ghi",
                     "GEMINI_API_" + "KEY=xyz123456", "token: 'tok_abcdef'", "sk-" + "abcdefghijklmnop",
                     "x " + "q" * 40):
            out = redact(line)
            self.assertIn("[redacted]", out, line)
            for secret in ("AIzaSy", "abc.def.ghi", "xyz123456", "tok_abcdef", "sk-abcdefghijklmnop", "q" * 40):
                self.assertNotIn(secret, out, line)
        plain = 'File "/opt/srd-playtest/opendm/opendm/demo/child.py", line 45, in _game'
        self.assertEqual(redact(plain), plain)

    def test_one_session_at_a_time_and_another_principal_cant_reach_it(self) -> None:
        r = self.rig()
        evs = _events(r.call("POST", "/v1/sessions", NEW))
        sid = evs[0]["data"]["session_id"]
        self.assertEqual(r.call("POST", "/v1/sessions", NEW).status, 503)
        other = r.headers("GET", f"/v1/sessions/{sid}/state", b"", principal="p2")
        self.assertEqual(r.call("GET", f"/v1/sessions/{sid}/state", headers=other).status, 404)

    def test_the_per_run_cap(self) -> None:
        r = self.rig(cap=1)
        sid = _events(r.call("POST", "/v1/sessions", NEW))[0]["data"]["session_id"]
        self.assertEqual([e["event"] for e in _events(r.call("POST", f"/v1/sessions/{sid}/end"))], ["end"])
        time.sleep(0.3)
        self.assertEqual(r.call("POST", "/v1/sessions", NEW).status, 503)

    # ---- opendm CoS 6172 (B1): the paid lane

    def _paid_env(self) -> tuple[list[str], dict]:
        made: list[str] = []

        def env(sid: str) -> dict[str, str]:
            made.append(sid)
            return {**os.environ, "SRD_BROKER_CHILD_KEY": "paid-lane-child-key"}
        return made, {"paid": env}

    def test_6172_a_paid_session_plays_under_its_lane_env_and_takes_no_demo_unit(self) -> None:
        made, lanes = self._paid_env()
        r = self.rig(cap=1, lane_env=lanes)
        resp = r.call("POST", "/v1/sessions", {**NEW, "lane": "paid"})
        self.assertEqual(resp.status, 200)
        sid = _events(resp)[0]["data"]["session_id"]
        self.assertEqual(made, [sid], "the paid lane's own environment (its tester's broker key)")
        self.assertEqual(r.front.current.lane, "paid")
        self.assertEqual([e["event"] for e in _events(r.call("POST", f"/v1/sessions/{sid}/end"))], ["end"])
        time.sleep(0.3)
        demo = r.call("POST", "/v1/sessions", NEW)  # cap=1: still there, the paid game took none of it
        self.assertEqual(demo.status, 200)
        dsid = _events(demo)[0]["data"]["session_id"]
        self.assertEqual(made, [sid], "a demo session never gets the paid environment")
        self.assertEqual([e["event"] for e in _events(r.call("POST", f"/v1/sessions/{dsid}/end"))], ["end"])
        time.sleep(0.3)
        self.assertEqual(r.call("POST", "/v1/sessions", NEW).status, 503, "the demo's unit is used")
        again = r.call("POST", "/v1/sessions", {**NEW, "lane": "paid"})
        self.assertEqual(again.status, 200, "the demo's session cap never refuses a paid game")
        again.read()

    def test_6172_the_demo_run_ending_ends_the_demo_lane_only(self) -> None:
        made, lanes = self._paid_env()
        r = self.rig(run_s=1.0, lane_env=lanes)
        sid = _events(r.call("POST", "/v1/sessions", {**NEW, "lane": "paid"}))[0]["data"]["session_id"]
        time.sleep(1.3)  # the demo run's deadline passes
        demo = r.call("POST", "/v1/sessions", NEW)
        self.assertEqual((demo.status, json.loads(demo.read())["error"]["message"]), (503, "the demo is over"))
        turn = r.call("POST", f"/v1/sessions/{sid}/turns", {"input": "look"})
        self.assertEqual(turn.status, 200, "a paid game keeps playing past the demo's deadline")
        self.assertEqual([e["event"] for e in _events(turn)], ["status", "text"])
        self.assertIsNone(r.front.current.proc.poll(), "and its process wasn't stopped")
        self.assertEqual([e["event"] for e in _events(r.call("POST", f"/v1/sessions/{sid}/end"))], ["end"])
        time.sleep(0.3)
        nxt = r.call("POST", "/v1/sessions", {**NEW, "lane": "paid"})
        self.assertEqual(nxt.status, 200, "a new paid game starts after the demo is over")
        nxt.read()

    def test_6172_an_unknown_or_unconfigured_lane_is_bad_input(self) -> None:
        plain = self.rig()
        resp = plain.call("POST", "/v1/sessions", {**NEW, "lane": "paid"})
        self.assertEqual((resp.status, json.loads(resp.read())["error"]["code"]), (400, "bad_input"))
        plain.close()
        _, lanes = self._paid_env()
        (self.tmp / "b").mkdir()
        r = _Rig(self.tmp / "b", lane_env=lanes)
        self.addCleanup(r.close)
        for lane in ("vip", 5, None, ""):
            resp = r.call("POST", "/v1/sessions", {**NEW, "lane": lane})
            self.assertEqual((resp.status, json.loads(resp.read())["error"]["code"]), (400, "bad_input"), lane)
        self.assertIsNone(r.front.current, "nothing started")

    def _gone(self, proc, within: float) -> bool:
        """True once ``proc`` has exited and been reaped by the gateway: no /proc entry (a zombie
        keeps one). Never polls it itself, which would reap it for the gateway."""
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            if proc.returncode is not None and not Path(f"/proc/{proc.pid}").exists():
                return True
            time.sleep(0.05)
        return False

    def test_5691_the_worker_s_end_reason_reaches_the_child_and_only_a_known_one(self) -> None:
        for d in ("idle", "ceiling", "bogus", "None"):
            (self.tmp / d).mkdir()
        for given, passed in (("idle", "idle"), ("ceiling", "ceiling"), ("bogus", None), (None, None)):
            with self.subTest(given=given):
                r = _Rig(self.tmp / str(given), cap=10)
                try:
                    sid = _events(r.call("POST", "/v1/sessions", NEW))[0]["data"]["session_id"]
                    body = {"reason": given} if given else None
                    (end,) = _events(r.call("POST", f"/v1/sessions/{sid}/end", body))
                    self.assertEqual(end["data"].get("why"), passed)
                finally:
                    r.close()
                time.sleep(0.2)

    @unittest.skipUnless(Path("/proc/self").exists(), "needs /proc")
    def test_5673_after_end_the_child_is_gone_and_reaped(self) -> None:
        """opendm CoS 5673: after its end the child exits and is waited on: no zombie. Three children:
        one that exits by itself, one that needs its stdin closed, one that needs SIGTERM."""
        for linger, within in (("no", 3.0), ("stdin", 3.0), ("term", 4.0)):
            with self.subTest(linger=linger):
                r = _Rig(self.tmp, extra_argv=("--linger", linger))
                r.front.end_grace_s = 1.0
                try:
                    sid = _events(r.call("POST", "/v1/sessions", NEW))[0]["data"]["session_id"]
                    proc = r.front.current.proc
                    self.assertEqual([e["event"] for e in _events(r.call("POST", f"/v1/sessions/{sid}/end"))], ["end"])
                    self.assertTrue(self._gone(proc, within), f"pid {proc.pid} still there ({linger})")
                    deadline = time.monotonic() + 2.0  # the retire thread logs just after the wait returns
                    while linger == "term" and time.monotonic() < deadline and not any(
                            "didn't exit after its end" in m for m in r.logged):
                        time.sleep(0.05)
                    stopped = [m for m in r.logged if "didn't exit after its end" in m]
                    self.assertEqual(bool(stopped), linger == "term", r.logged)
                finally:
                    r.close()

    @unittest.skipUnless(Path("/proc/self").exists(), "needs /proc")
    def test_5673_a_child_killed_from_outside_is_reaped_without_another_request(self) -> None:
        import os
        import signal

        r = self.rig()
        _events(r.call("POST", "/v1/sessions", NEW))
        proc = r.front.current.proc
        os.kill(proc.pid, signal.SIGKILL)  # what Infra Ops had to do, by hand
        self.assertTrue(self._gone(proc, 3.0), f"pid {proc.pid} left a zombie")

    def test_end_carries_spent_usd_from_the_session_s_broker_runs(self) -> None:
        """CoS 5106/5117: the child's broker game id is the session id; the end event says what it cost."""
        asked = []
        r = self.rig(spend=lambda sid: asked.append(sid) or 0.0731)
        sid = _events(r.call("POST", "/v1/sessions", NEW))[0]["data"]["session_id"]
        state = json.loads(r.call("GET", f"/v1/sessions/{sid}/state").read())
        self.assertEqual(state["game_id"], sid)
        (end,) = _events(r.call("POST", f"/v1/sessions/{sid}/end"))
        self.assertEqual((end["event"], end["data"]["spent_usd"]), ("end", 0.0731))
        self.assertEqual(asked, [sid])

    def test_end_leaves_spent_usd_out_when_the_cost_isnt_found(self) -> None:
        for spend in (lambda sid: None, lambda sid: 1 / 0, None):
            with self.subTest(spend=spend):
                r = _Rig(self.tmp, spend=spend)
                try:
                    sid = _events(r.call("POST", "/v1/sessions", NEW))[0]["data"]["session_id"]
                    (end,) = _events(r.call("POST", f"/v1/sessions/{sid}/end"))
                    self.assertEqual(end["data"], {"reason": "ended_by_player"})
                finally:
                    r.close()
                time.sleep(0.2)

    def test_game_spend_sums_the_game_s_runs_or_is_none(self) -> None:
        from srd2024.gateway.store import Store

        st = Store(self.tmp / "gw.sqlite")
        self.assertIsNone(st.game_spend("abc"))
        tid = st.create_tester("t1", start_tokens=1, token_ttl_days=1)
        run_id, _ = st.create_run(tid, "dm", 3600, "h", game_id="abc")
        st.x("UPDATE runs SET cost_usd=0.25 WHERE run_id=?", (run_id,))
        self.assertAlmostEqual(st.game_spend("abc"), 0.25)
        self.assertIsNone(st.game_spend("other"))

    def test_a_5s_wall_clock_is_stopped_from_outside_and_the_run_stays_dead(self) -> None:
        r = self.rig(run_s=5)
        five = {**NEW, "limit": {"limit_type": "wall_clock", "limit_value": 5}}
        sid = _events(r.call("POST", "/v1/sessions", five))[0]["data"]["session_id"]
        t0 = time.monotonic()
        resp = r.call("POST", f"/v1/sessions/{sid}/turns", {"input": "slow walk"})  # hangs past the deadline
        evs = _events(resp)
        self.assertLess(time.monotonic() - t0, 8)
        self.assertEqual([e["event"] for e in evs][-2:], ["limit", "end"])
        self.assertEqual(evs[-1]["data"]["reason"], "deadline")
        proc = r.front.current.proc
        self.assertEqual(proc.wait(timeout=5), 0)  # exited on its SIGTERM handler
        self.assertTrue(r.front.current.backstop.fired.is_set())
        self.assertTrue((self.tmp / "outbox" / f"{sid}.sqlite").exists())
        self.assertTrue((self.tmp / "outbox" / f"{sid}.done").exists())
        self.assertEqual(r.call("POST", "/v1/sessions", NEW).status, 503)
        self.assertEqual(r.call("GET", f"/v1/sessions/{sid}/state").status, 503)
        again = RunState(self.tmp / "run.json", deadline_epoch=time.time() + 600, session_cap=9)  # a restart
        self.assertFalse(again.check())
        self.assertFalse(again.claim())


if __name__ == "__main__":
    unittest.main()


class EntrypointTests(unittest.TestCase):
    """CoS 5158: the front as `python -m srd2024.gateway.demo_front --config` builds it."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.addCleanup(self._td.cleanup)
        sf = self.tmp / "secret"
        sf.write_bytes(SECRET)
        sf.chmod(0o600)
        self.cfg = {"secret_file": str(sf), "gateway_db": str(self.tmp / "gateway.sqlite3"),
                    "run_state": str(self.tmp / "run.json"), "deadline_epoch": time.time() + 600, "session_cap": 3,
                    "child_argv": [sys.executable, str(FAKE)], "save_dir": str(self.tmp),
                    "outbox": str(self.tmp / "outbox"), "host": "127.0.0.1", "port": 0}

    def test_the_end_event_carries_spent_usd_through_the_real_constructor(self) -> None:
        from srd2024.gateway.demo_front import build
        from srd2024.gateway.store import Store

        front = build(self.cfg)
        srv = make_server(front)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        r = _Rig.__new__(_Rig)
        r.front, r.srv, r.port = front, srv, srv.server_address[1]
        sid = _events(r.call("POST", "/v1/sessions", NEW))[0]["data"]["session_id"]
        st = Store(Path(self.cfg["gateway_db"]))  # the broker's side: a run under this session's game id
        tid = st.create_tester("demo", start_tokens=1, token_ttl_days=1)
        run_id, _ = st.create_run(tid, "dm", 3600, "h", game_id=sid)
        st.x("UPDATE runs SET cost_usd=0.042 WHERE run_id=?", (run_id,))
        (end,) = _events(r.call("POST", f"/v1/sessions/{sid}/end"))
        self.assertEqual(end["data"]["spent_usd"], 0.042)

    def test_no_runs_no_spent_usd(self) -> None:
        from srd2024.gateway.demo_front import build

        front = build(self.cfg)
        srv = make_server(front)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        r = _Rig.__new__(_Rig)
        r.front, r.srv, r.port = front, srv, srv.server_address[1]
        sid = _events(r.call("POST", "/v1/sessions", NEW))[0]["data"]["session_id"]
        (end,) = _events(r.call("POST", f"/v1/sessions/{sid}/end"))
        self.assertNotIn("spent_usd", end["data"])

    def test_the_secret_file_must_be_private_and_the_config_complete(self) -> None:
        from srd2024.gateway.demo_front import build

        Path(self.cfg["secret_file"]).chmod(0o644)
        with self.assertRaisesRegex(ValueError, "mode 600"):
            build(self.cfg)
        Path(self.cfg["secret_file"]).chmod(0o600)
        with self.assertRaisesRegex(ValueError, "missing gateway_db"):
            build({k: v for k, v in self.cfg.items() if k != "gateway_db"})


def _recv_until_eof(sock: socket.socket) -> bytes:
    chunks: list[bytes] = []
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _recv_single_response(sock: socket.socket) -> bytes:
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            return buf
        buf += chunk
    head, rest = buf.split(b"\r\n\r\n", 1)
    cl = 0
    for line in head.split(b"\r\n")[1:]:
        k, _, v = line.partition(b":")
        if k.strip().lower() == b"content-length":
            cl = int(v.strip())
    while len(rest) < cl:
        chunk = sock.recv(4096)
        if not chunk:
            break
        rest += chunk
    return head + b"\r\n\r\n" + rest[:cl]


class DemoFrontFramingAndTimestampTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name)

    def _start_server(self, *, read_timeout_s: float = 5.0) -> tuple[DemoFront, int]:
        run = RunState(self.tmp / "run.json", deadline_epoch=time.time() + 600, session_cap=3)
        front = DemoFront(
            verifier=Verifier(SECRET),
            run=run,
            child_argv=[sys.executable, str(FAKE)],
            save_dir=self.tmp,
            outbox=self.tmp / "outbox",
        )
        srv = make_server(front, read_timeout_s=read_timeout_s)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def _cleanup() -> None:
            s = front.current
            if s is not None and s.proc.poll() is None:
                s.proc.kill()
            srv.shutdown()
            srv.server_close()

        self.addCleanup(_cleanup)
        return front, srv.server_address[1]

    def test_verifier_rejects_non_ascii_and_oversized_timestamps(self) -> None:
        v = Verifier(SECRET, clock=lambda: 1_750_000_000.0)
        for bad_ts in ("\xb2", "²", "٥", "-1", "+1750000000", "1750000000\n", "9" * 5000, ""):
            with self.subTest(ts=bad_ts):
                headers = {
                    "X-Demo-Principal": "probe",
                    "X-Demo-Timestamp": bad_ts,
                    "X-Demo-Nonce": "a" * 16,
                    "X-Demo-Signature": "deadbeef",
                }
                self.assertIsNone(v.principal("GET", "/v1/sessions", headers, b""))

    def test_oversized_content_length_returns_single_413_and_closes(self) -> None:
        _, port = self._start_server()
        smuggled = b"GET /v1/probe-marker HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
        pad = b"A" * (MAX_BODY + 1)
        req = (
            f"POST /v1/sessions HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n"
            f"Content-Length: {len(pad) + len(smuggled)}\r\n"
            f"\r\n"
        ).encode("ascii") + pad + smuggled
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(req)
            resp = _recv_until_eof(sock)
        self.assertEqual(resp.count(b"HTTP/1.1 "), 1, resp)
        self.assertTrue(resp.startswith(b"HTTP/1.1 413 "), resp)
        self.assertIn(b"connection: close", resp.lower())

    def test_negative_content_length_rejected_immediately_without_eof(self) -> None:
        _, port = self._start_server()
        req = (
            b"POST /v1/sessions HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Length: -1\r\n"
            b"Connection: close\r\n"
            b"\r\n"
            + b"B" * 20000
        )
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(req)
            # Do not half-close write side; server must reject immediately and close.
            resp = _recv_until_eof(sock)
        self.assertEqual(resp.count(b"HTTP/1.1 "), 1, resp)
        self.assertTrue(resp.startswith(b"HTTP/1.1 400 "), resp)
        self.assertIn(b"connection: close", resp.lower())

    def test_duplicate_and_conflicting_content_length_rejected_with_400_and_close(self) -> None:
        _, port = self._start_server()
        cases = [
            (
                "duplicate_headers",
                b"POST /v1/sessions HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Length: 5\r\n"
                b"Content-Length: 10\r\n"
                b"\r\n"
                b"12345"
                b"GET /v1/probe HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            ),
            (
                "comma_separated",
                b"POST /v1/sessions HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Length: 5, 10\r\n"
                b"\r\n"
                b"12345"
                b"GET /v1/probe HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            ),
        ]
        for label, req in cases:
            with self.subTest(case=label):
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    sock.sendall(req)
                    resp = _recv_until_eof(sock)
                self.assertEqual(resp.count(b"HTTP/1.1 "), 1, resp)
                self.assertTrue(resp.startswith(b"HTTP/1.1 400 "), resp)
                self.assertIn(b"connection: close", resp.lower())

    def test_transfer_encoding_rejected_with_411_or_400_and_close(self) -> None:
        _, port = self._start_server()
        cases = [
            (
                "te_only",
                b"411",
                b"POST /v1/sessions HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Transfer-Encoding: chunked\r\n"
                b"\r\n"
                b"0\r\n\r\n"
                b"GET /v1/probe HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            ),
            (
                "te_and_cl",
                b"400",
                b"POST /v1/sessions HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Transfer-Encoding: chunked\r\n"
                b"Content-Length: 5\r\n"
                b"\r\n"
                b"0\r\n\r\n",
            ),
        ]
        for label, expected_code, req in cases:
            with self.subTest(case=label):
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    sock.sendall(req)
                    resp = _recv_until_eof(sock)
                self.assertEqual(resp.count(b"HTTP/1.1 "), 1, resp)
                self.assertTrue(resp.startswith(b"HTTP/1.1 " + expected_code + b" "), resp)
                self.assertIn(b"connection: close", resp.lower())

    def test_truncated_body_returns_400_and_closes(self) -> None:
        _, port = self._start_server()
        req = (
            b"POST /v1/sessions HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Length: 100\r\n"
            b"\r\n"
            b"short-body"
        )
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(req)
            sock.shutdown(socket.SHUT_WR)
            resp = _recv_until_eof(sock)
        self.assertEqual(resp.count(b"HTTP/1.1 "), 1, resp)
        self.assertTrue(resp.startswith(b"HTTP/1.1 400 "), resp)
        self.assertIn(b"connection: close", resp.lower())

    def test_stalled_body_read_times_out_and_closes(self) -> None:
        _, port = self._start_server(read_timeout_s=0.3)
        req = (
            b"POST /v1/sessions HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Length: 100\r\n"
            b"\r\n"
            b"partial"
        )
        t0 = time.monotonic()
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(req)
            # Hold write side open; server read timeout must close the socket promptly.
            resp = _recv_until_eof(sock)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 3.0)
        self.assertEqual(resp, b"")

    def test_superscript_timestamp_over_http_returns_401(self) -> None:
        _, port = self._start_server()
        req = (
            b"GET /v1/sessions HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"X-Demo-Principal: probe\r\n"
            b"X-Demo-Timestamp: \xb2\r\n"
            b"X-Demo-Nonce: aaaaaaaaaaaaaaaa\r\n"
            b"X-Demo-Signature: deadbeef\r\n"
            b"Connection: close\r\n"
            b"\r\n"
        )
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(req)
            resp = _recv_until_eof(sock)
        self.assertEqual(resp.count(b"HTTP/1.1 "), 1, resp)
        self.assertTrue(resp.startswith(b"HTTP/1.1 401 "), resp)

    def test_keep_alive_and_long_lived_sse_still_work(self) -> None:
        _, port = self._start_server(read_timeout_s=0.5)
        # 1. Two sequential JSON responses on one HTTP/1.1 keep-alive connection.
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(b"GET /v1/sessions HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            r1 = _recv_single_response(sock)
            self.assertTrue(r1.startswith(b"HTTP/1.1 401 "), r1)
            sock.sendall(b"GET /v1/sessions HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            r2 = _recv_until_eof(sock)
            self.assertTrue(r2.startswith(b"HTTP/1.1 401 "), r2)

        # 2. SSE turn that pauses longer than read_timeout_s (1.5s > 0.5s) still completes with Connection: close.
        def _signed(method: str, path: str, obj: dict | None = None) -> http.client.HTTPResponse:
            body = json.dumps(obj).encode() if obj is not None else b""
            ts, n = str(int(time.time())), secrets.token_hex(16)
            headers = {
                "X-Demo-Principal": "p1",
                "X-Demo-Timestamp": ts,
                "X-Demo-Nonce": n,
                "X-Demo-Signature": sign(SECRET, method, path, ts, n, "p1", body),
                "Content-Type": "application/json",
            }
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request(method, path, body=body, headers=headers)
            return c.getresponse()

        create_resp = _signed("POST", "/v1/sessions", NEW)
        self.assertEqual(create_resp.status, 200)
        self.assertEqual((create_resp.getheader("Connection") or "").lower(), "close")
        sid = _events(create_resp)[0]["data"]["session_id"]

        turn_resp = _signed("POST", f"/v1/sessions/{sid}/turns", {"input": "pause, then look"})
        self.assertEqual(turn_resp.status, 200)
        self.assertEqual((turn_resp.getheader("Connection") or "").lower(), "close")
        self.assertEqual([e["event"] for e in _events(turn_resp)], ["status", "text"])

