"""#189: the H1 probe scripts are well-formed and cover the CTO's probe list (they're run only by Infra Ops)."""

from __future__ import annotations

import importlib.util
import json
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from tests.helpers import REPO_ROOT


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "deploy" / "sprite" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestConnectorProbe(unittest.TestCase):
    def test_covers_the_cto_probe_list(self) -> None:
        mod = _load("probe_connector")
        names = {c[0] for c in mod.cases("https://api.sprites.dev/v1/gateway/s/c", "gemini-4-neon")}
        for want in ("openai_compat_chat", "native_generateContent", "native_streamGenerateContent",
                     "native_countTokens", "files_api_list", "off_list_other", "query_string_on_allowed",
                     "case_variant_path", "trailing_slash", "dotdot_traversal", "encoded_slash_traversal"):
            self.assertIn(want, names)
        for _, _, body, _, _ in mod.cases("https://api.sprites.dev/v1/gateway/s/c", "m"):
            if body and "generationConfig" in body:
                self.assertEqual(body["generationConfig"]["maxOutputTokens"], 1, "tiny spend")
            if body and "max_tokens" in body:
                self.assertEqual(body["max_tokens"], 1)

    def test_refuses_anything_but_a_sprites_gateway_url(self) -> None:
        mod = _load("probe_connector")
        self.assertEqual(mod.main(["--gateway", "https://generativelanguage.googleapis.com"]), 2)


class TestIpProbe(unittest.TestCase):
    def test_echo_server_and_verdict_logic(self) -> None:
        mod = _load("ip_probe_server")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), mod.Echo)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        got = json.loads(urllib.request.urlopen(urllib.request.Request(url + "/", headers={"X-Real-IP": "1.2.3.4"}),
                                                timeout=5).read())
        self.assertEqual({k.lower(): v for k, v in got["headers"].items()}["x-real-ip"], "1.2.3.4")
        # Locally there's no proxy: every forged header arrives as forged, so nothing may be trusted.
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            mod.client(url, "127.0.0.1")
        self.assertIsNone(json.loads(buf.getvalue())["trust"])


if __name__ == "__main__":
    unittest.main()
