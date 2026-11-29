"""#182 x #181: the gateway in front of the real `bin/srd-web --gateway` (contract v1), not the fake child.

Proves the two halves fit: the page and API load through the proxy (public Host, injected bearer, no #token), a
same-origin POST reaches srd-web's own validation, a cross-origin POST is refused by srd-web, and the child itself
is useless without the gateway-held token.
"""

from __future__ import annotations

import http.client
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from srd2024.gateway.httputil import SESSION_COOKIE
from srd2024.gateway.server import Gateway
from tests.helpers import REPO_ROOT
from tests.test_gateway import API_KEY, ORIGIN, Clock, FakeProvider, make_config


class TestGatewayWithRealSrdWeb(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cfg = make_config(Path(cls.tmp.name) / "gw", srd_web_cmd=[sys.executable, str(REPO_ROOT / "bin" / "srd-web")],
                          rules_path=str(REPO_ROOT / "dist" / "rules.json"))
        cls.gw = Gateway(cfg, transport=FakeProvider(), api_key=API_KEY, clock=Clock())
        cls.gw.start()
        cls.port = cls.gw.public_server.server_address[1]
        code = cls.gw.store.create_invite("alice", 7)
        _, headers, _ = cls._req("GET", f"/i/{code}")
        cls.cookie = re.match(rf"{SESSION_COOKIE}=([A-Za-z0-9_-]+);", headers["set-cookie"]).group(1)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.gw.shutdown()
        cls.tmp.cleanup()

    @classmethod
    def _req(cls, method: str, path: str, *, cookie: str | None = None, body: Any = None,
             headers: dict[str, str] | None = None, port: int | None = None) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port or cls.port, timeout=60)
        h = dict(headers or {})
        if cookie:
            h["Cookie"] = f"{SESSION_COOKIE}={cookie}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
            h.setdefault("Origin", ORIGIN)
            h.setdefault("Sec-Fetch-Site", "same-origin")
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        out = (r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
        conn.close()
        return out

    def test_page_and_api_load_through_the_gateway(self) -> None:
        status, headers, body = self._req("GET", "/", cookie=self.cookie)
        self.assertEqual(status, 200)
        self.assertIn(b"<html", body.lower())
        self.assertIn("content-security-policy", headers, "srd-web's CSP survives the proxy")
        self.assertIn("strict-transport-security", headers)
        self.assertNotIn("server", headers)
        status, _, body = self._req("GET", "/api/state", cookie=self.cookie)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "builder")

    def test_same_origin_post_reaches_srd_web_and_cross_origin_is_refused(self) -> None:
        status, _, body = self._req("POST", "/api/builder/budget", cookie=self.cookie, body={})
        self.assertEqual(status, 400, body)  # srd-web's own validation answered: Origin and token got through
        self.assertIn(b"party_levels", body)
        status, _, _ = self._req("POST", "/api/builder/budget", cookie=self.cookie, body={},
                                 headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)

    def test_the_child_port_is_useless_without_the_gateway_token(self) -> None:
        self._req("GET", "/api/state", cookie=self.cookie)
        child = self.gw.children.get(str(self.gw.store.tester_by_handle("alice")["id"]))
        self.assertIsNotNone(child)
        status, _, _ = self._req("GET", "/api/state", port=child.port, headers={"Host": "play.example.test"})
        self.assertIn(status, (401, 403))
        status, _, _ = self._req("GET", "/api/state", port=child.port, headers={
            "Host": "play.example.test", "Authorization": "Bearer " + "x" * 43})
        self.assertIn(status, (401, 403))


if __name__ == "__main__":
    unittest.main()
