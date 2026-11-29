"""#182: fuzz and property tests for the gateway's request parsing (deterministic seeds, stdlib only).

Every parser on the internet-facing path gets seeded random input: it must refuse or accept cleanly, never raise
anything but its own BadRequest, never accept something malformed, and the live server must keep answering.
"""

from __future__ import annotations

import json
import random
import socket
import string
import tempfile
import unittest
from pathlib import Path

from srd2024.gateway import feedback as fb
from srd2024.gateway.httputil import (
    SESSION_COOKIE,
    BadRequest,
    bearer,
    json_depth_ok,
    parse_json_body,
    session_secret_from_cookie_header,
)
from tests.test_gateway import API_KEY, Clock, FakeProvider, make_config

ROUNDS = 3000
PRINTABLE = string.printable + "é☃\x00\x7f\x1b"


def rnd_text(r: random.Random, n: int) -> str:
    return "".join(r.choice(PRINTABLE) for _ in range(r.randint(0, n)))


class TestParsersFuzz(unittest.TestCase):
    def test_cookie_parser_accepts_only_one_well_formed_session_cookie(self) -> None:
        r = random.Random(182)
        good = "A" * 43
        self.assertEqual(session_secret_from_cookie_header(f"{SESSION_COOKIE}={good}"), good)
        self.assertEqual(session_secret_from_cookie_header(f"a=b; {SESSION_COOKIE}={good}; c=d"), good)
        for _ in range(ROUNDS):
            parts = []
            for _ in range(r.randint(0, 6)):
                name = r.choice([SESSION_COOKIE, "a", rnd_text(r, 10)])
                value = r.choice([good, rnd_text(r, 60), '"' + good + '"', ""])
                parts.append(f"{name}{r.choice(['=', '', '=='])}{value}")
            header = r.choice(["; ", ";", ", ", " ;"]).join(parts)
            got = session_secret_from_cookie_header(header)
            if got is not None:
                self.assertRegex(got, r"^[A-Za-z0-9_-]{16,128}$")
                self.assertEqual(header.count(SESSION_COOKIE + "="), 1, header)
        self.assertIsNone(session_secret_from_cookie_header(f"{SESSION_COOKIE}={good}; {SESSION_COOKIE}={good}"))
        self.assertIsNone(session_secret_from_cookie_header(f"{SESSION_COOKIE}={good}" + "; x=y" * 4000))  # over the cap

    def test_bearer_parser(self) -> None:
        r = random.Random(7)
        for _ in range(ROUNDS):
            h = r.choice(["Bearer ", "bearer ", "Basic ", "", "Bearer"]) + rnd_text(r, 80)
            got = bearer(h)
            if got is not None:
                self.assertRegex(got, r"^[A-Za-z0-9_-]{16,128}$")

    def test_json_body_never_raises_anything_but_bad_request(self) -> None:
        r = random.Random(11)
        samples = [b"{" * 10000, b"[" * 100000 + b"]" * 100000, b'{"a": NaN}', b'{"a": Infinity}', b"\xff\xfe",
                   json.dumps({"a": json.loads("[" * 40 + "1" + "]" * 40)}).encode()]
        samples += [bytes(r.randint(0, 255) for _ in range(r.randint(0, 200))) for _ in range(ROUNDS)]
        for raw in samples:
            try:
                v = parse_json_body(raw)
            except BadRequest as exc:
                self.assertIn(exc.status, (400,))
                continue
            self.assertTrue(json_depth_ok(v, 32))

    def test_json_depth_check_is_iterative(self) -> None:
        deep: list = []
        cur = deep
        for _ in range(100_000):
            nxt: list = []
            cur.append(nxt)
            cur = nxt
        self.assertFalse(json_depth_ok(deep, 64))

    def test_question_picker_and_validator_survive_hostile_traces(self) -> None:
        r = random.Random(3)
        run_id = "r_" + "A" * 22

        def junk(depth: int = 0):
            k = r.randint(0, 6 if depth < 4 else 3)
            if k == 0:
                return rnd_text(r, 20)
            if k == 1:
                return r.randint(-10, 10)
            if k == 2:
                return None
            if k == 3:
                return r.random()
            if k == 4:
                return [junk(depth + 1) for _ in range(r.randint(0, 4))]
            return {r.choice(["actions", "rooms", "intent", "seq", "round", "actor_id", "type", "driver", "x"]):
                    junk(depth + 1) for _ in range(r.randint(0, 5))}

        for _ in range(1000):
            q = fb.pick_decision_question(junk(), run_id)
            if q is not None:
                self.assertRegex(q["id"], r"^q_[0-9a-f]{16}$")
                self.assertLessEqual(len(q["text"]), 300)
            self.assertIsInstance(fb.validate_feedback(junk(), q), list)
        self.assertIsNone(fb.pick_decision_question({"actions": []}, "../../etc/passwd"))


class TestLiveServerFuzz(unittest.TestCase):
    def test_raw_garbage_requests_never_take_the_gateway_down(self) -> None:
        from srd2024.gateway.server import Gateway

        with tempfile.TemporaryDirectory() as tmp:
            gw = Gateway(make_config(Path(tmp) / "gw"), transport=FakeProvider(), api_key=API_KEY, clock=Clock())
            gw.start()
            try:
                port = gw.public_server.server_address[1]
                r = random.Random(99)
                lines = [
                    b"GET //evil.example/ HTTP/1.1\r\nHost: x\r\n\r\n",
                    b"GET http://evil.example/ HTTP/1.1\r\nHost: x\r\n\r\n",
                    b"POST /gw/feedback HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
                    b"POST /x HTTP/1.1\r\nHost: x\r\nContent-Length: 99999999999\r\n\r\n",
                    b"GET /i/" + b"A" * 5000 + b" HTTP/1.1\r\nHost: x\r\n\r\n",
                    b"GET / HTTP/1.1\r\nCookie: " + b"x" * 70000 + b"\r\n\r\n",
                    b"DELETE / HTTP/1.1\r\nHost: x\r\n\r\n",
                ]
                lines += [bytes(r.randint(0, 255) for _ in range(r.randint(1, 300))) for _ in range(150)]
                for raw in lines:
                    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
                        s.sendall(raw)
                        s.shutdown(socket.SHUT_WR)
                        try:
                            resp = s.recv(256)
                        except OSError:
                            resp = b""
                        self.assertNotIn(b" 500 ", resp[:20], raw[:60])
                        self.assertNotIn(b" 200 ", resp[:20], raw[:60])
                with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
                    s.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                    self.assertIn(b" 200 ", s.recv(256)[:20], "still serving after the fuzz")
                self.assertEqual(gw.children.live_count(), 0, "nothing unauthenticated spawned a child")
            finally:
                gw.shutdown()


if __name__ == "__main__":
    unittest.main()
