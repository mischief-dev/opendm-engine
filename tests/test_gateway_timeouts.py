"""#185 (#72 exposure gate d): the gateway's listeners can't be held open by slow clients (slow-loris).

- A quiet connection is closed after `read_timeout_s`.
- The request line, headers and body must arrive within `request_read_deadline_s`, even when a client dribbles one
  byte at a time faster than the per-read timeout.
- Once a request is fully read, the deadline no longer applies: a slow proxied response still comes back.
"""

from __future__ import annotations

import socket
import time
import unittest
from typing import Any

from tests.test_gateway import GatewayCase

READ_TIMEOUT = 1.0
DEADLINE = 2.5


class TestReadTimeouts(GatewayCase):
    config_over: dict[str, Any] = {"limits": {"read_timeout_s": READ_TIMEOUT, "request_read_deadline_s": DEADLINE,
                                              "child_start_timeout_s": 10, "child_term_grace_s": 3,
                                              "tester_burst": 1000, "tester_rps": 1000}}

    def _closed_within(self, sock: socket.socket, seconds: float) -> float:
        """Seconds until the server closes the connection (EOF or reset); fails if it stays open."""
        start = time.monotonic()
        sock.settimeout(0.2)
        while time.monotonic() - start < seconds:
            try:
                data = sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                return time.monotonic() - start
            if data == b"":
                return time.monotonic() - start
            # a 408/400 answer may arrive before the close; keep reading until EOF
        self.fail(f"connection still open after {seconds}s")

    def _dribble(self, sock: socket.socket, data: bytes, gap: float, budget: float) -> bool:
        """Send `data` one byte every `gap` seconds; True if the server cut us off before we finished."""
        start = time.monotonic()
        for b in data:
            if time.monotonic() - start > budget:
                return False
            try:
                sock.sendall(bytes([b]))
            except OSError:
                return True
            time.sleep(gap)
        return False

    def _ports(self) -> list[tuple[str, int]]:
        return [("public", self.port), ("broker", self.gw.broker_server.server_address[1])]

    def test_idle_connections_are_closed_on_both_listeners(self) -> None:
        for name, port in self._ports():
            with self.subTest(listener=name), socket.create_connection(("127.0.0.1", port)) as s:
                self.assertLess(self._closed_within(s, READ_TIMEOUT + 3), READ_TIMEOUT + 3)

    def test_dribbled_headers_hit_the_request_deadline(self) -> None:
        head = b"GET /healthz HTTP/1.1\r\nHost: x\r\n" + b"X-Pad: " + b"a" * 400 + b"\r\n\r\n"
        for name, port in self._ports():
            with self.subTest(listener=name), socket.create_connection(("127.0.0.1", port)) as s:
                start = time.monotonic()
                cut = self._dribble(s, head, gap=READ_TIMEOUT / 4, budget=DEADLINE + 4)
                if not cut:
                    self._closed_within(s, DEADLINE + 4 - (time.monotonic() - start))
                self.assertLess(time.monotonic() - start, DEADLINE + 4)

    def test_dribbled_body_hits_the_request_deadline(self) -> None:
        cookie = self.join("alice")
        head = (f"POST /gw/feedback HTTP/1.1\r\nHost: x\r\nCookie: __Host-srdpt={cookie}\r\n"
                "Origin: https://play.example.test\r\nContent-Type: application/json\r\nContent-Length: 400\r\n\r\n")
        with socket.create_connection(("127.0.0.1", self.port)) as s:
            s.sendall(head.encode())
            start = time.monotonic()
            cut = self._dribble(s, b"{" + b" " * 398 + b"}", gap=READ_TIMEOUT / 4, budget=DEADLINE + 4)
            if not cut:
                self._closed_within(s, DEADLINE + 4 - (time.monotonic() - start))
            self.assertLess(time.monotonic() - start, DEADLINE + 4)

    def test_a_slow_response_after_a_complete_request_is_not_cut_off(self) -> None:
        cookie = self.join("alice")
        self.req("GET", "/echo", cookie=cookie)  # spawn the child first
        start = time.monotonic()
        status, _, body = self.req("GET", f"/slow={DEADLINE + 1}", cookie=cookie)
        self.assertEqual(status, 200, body)
        self.assertGreater(time.monotonic() - start, DEADLINE)

    def test_normal_keep_alive_requests_still_work(self) -> None:
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        for _ in range(3):
            conn.request("GET", "/healthz")
            r = conn.getresponse()
            r.read()
            self.assertEqual(r.status, 200)
        conn.close()


if __name__ == "__main__":
    unittest.main()
