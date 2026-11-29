"""#213: a redeemed invite must reach the game, even next to the Sprites login cookie.

Covers the 200 interstitial from /i/<code> (headers, cookie attributes, hashed script, no reflected code), the
unchanged redeem semantics (single use, one 404 for invalid and used codes), the cookie parser that reads only
__Host-srdpt and skips foreign or malformed cookies, and the access log (route, status, cookie y/n, valid y/n).
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import random
import re
import time
import unittest

from srd2024.gateway.httputil import MAX_COOKIE_HEADER, SESSION_COOKIE, session_secret_from_cookie_header
from srd2024.gateway.server import JOINED_PAGE
from tests.test_gateway import GatewayCase

GOOD = "A" * 43
# The shape of a real url-auth login cookie: long, base64url/JWT-ish, with characters our own secret never has.
SPRITES_COOKIE = "sprite_auth=" + "eyJhbGciOiJIUzI1NiJ9." + "x" * 6000 + ".sig/+=="


def _sha256_source(src: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(src.encode()).digest()).decode() + "'"


class TestInterstitial(GatewayCase):
    def test_invite_returns_a_200_page_that_sets_a_strict_cookie_and_navigates_same_origin(self) -> None:
        code = self.gw.store.create_invite("alice", 7)
        status, headers, body = self.req("GET", f"/i/{code}")
        self.assertEqual(status, 200)
        self.assertNotIn("location", headers, "no redirect: the cookie must land before the navigation to /")
        self.assertEqual(headers["content-type"], "text/html; charset=utf-8")
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(headers["referrer-policy"], "no-referrer")

        cookie = headers["set-cookie"]
        self.assertRegex(cookie, rf"^{re.escape(SESSION_COOKIE)}=[A-Za-z0-9_-]{{16,128}}; ")
        for attr in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/", f"Max-Age={30 * 86400}"):
            self.assertIn(attr, cookie.split("; "))
        self.assertNotIn("Lax", cookie)
        self.assertNotIn("Domain", cookie)

        page = body.decode()
        self.assertEqual(body, JOINED_PAGE, "fixed bytes: nothing about the request is reflected")
        self.assertNotIn(code, page)
        self.assertNotIn("refresh", page.lower(), "no meta refresh")
        self.assertIn('<a href="/">Continue</a>', page)
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        self.assertEqual(scripts, ["location.replace('/');"])
        styles = re.findall(r"<style>(.*?)</style>", page, re.S)
        self.assertEqual(len(styles), 1)
        self.assertNotIn(" style=", page, "inline style attributes would need 'unsafe-inline'")

        csp = {d.split(" ", 1)[0]: d.split(" ", 1)[1] if " " in d else "" for d in
               (x.strip() for x in headers["content-security-policy"].split(";"))}
        self.assertNotIn("unsafe-inline", headers["content-security-policy"])
        self.assertNotIn("unsafe-eval", headers["content-security-policy"])
        self.assertEqual(csp["default-src"], "'none'")
        self.assertEqual(csp["script-src"], _sha256_source(scripts[0]), "only that script, by hash")
        self.assertEqual(csp["style-src"], _sha256_source(styles[0]))
        self.assertEqual(csp["frame-ancestors"], "'none'")
        self.assertEqual(csp["form-action"], "'none'")
        self.assertEqual(csp["base-uri"], "'none'")

        secret = re.match(rf"{SESSION_COOKIE}=([A-Za-z0-9_-]+);", cookie).group(1)
        self.assertNotIn(secret.encode(), body)
        self.assertEqual(self.req("GET", "/echo", cookie=secret)[0], 200, "the cookie it set opens the game")

    def test_redeem_semantics_are_unchanged(self) -> None:
        code = self.gw.store.create_invite("bob", 7)
        self.assertEqual(self.req("GET", f"/i/{code}")[0], 200)
        used = self.req("GET", f"/i/{code}")
        wrong = self.req("GET", "/i/" + "B" * 22)
        malformed = self.req("GET", "/i/not-a-code")
        for name, (status, headers, body) in {"used": used, "wrong": wrong, "malformed": malformed}.items():
            with self.subTest(name):
                self.assertEqual(status, 404)
                self.assertNotIn("set-cookie", headers)
                self.assertEqual(body, used[2], "invalid and used codes are indistinguishable")
        self.assertEqual(self.req("HEAD", f"/i/{self.gw.store.create_invite('carol', 7)}")[0], 405)


class TestForeignCookies(GatewayCase):
    def raw_get(self, path: str, cookie_headers: list[str]) -> int:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.putrequest("GET", path)
        for value in cookie_headers:
            conn.putheader("Cookie", value)
        conn.endheaders()
        r = conn.getresponse()
        r.read()
        conn.close()
        return r.status

    def test_a_valid_session_is_accepted_next_to_large_or_malformed_foreign_cookies(self) -> None:
        secret = self.join("dave")
        s = f"{SESSION_COOKIE}={secret}"
        headers = {
            "large sprites login cookie first": f"{SPRITES_COOKIE}; {s}",
            "large sprites login cookie last": f"{s}; {SPRITES_COOKIE}",
            "no equals sign": f"garbage; {s}",
            "empty name": f"=x; {s}",
            "space in name": f"a b=c; {s}",
            "odd name characters": f"(weird)=1; ä=ü; {s}",
            "non-ascii value": f"pref=café; {s}",
            "control character": f"x=\x01; {s}",
            "comma separated junk": f"a=1, b=2; {s}",
            "empty parts": f";;; {s};;",
            "quoted session value": f'other=1; {SESSION_COOKIE}="{secret}"',
        }
        for name, value in headers.items():
            with self.subTest(name):
                self.assertEqual(self.raw_get("/echo", [value.encode("latin-1").decode("latin-1")]), 200)

    def test_session_in_a_separate_cookie_header_is_found(self) -> None:
        secret = self.join("erin")
        self.assertEqual(self.raw_get("/echo", [SPRITES_COOKIE, f"{SESSION_COOKIE}={secret}"]), 200)

    def test_missing_invalid_duplicate_or_oversize_session_is_401(self) -> None:
        secret = self.join("frank")
        cases = {
            "no cookie at all": [],
            "only the sprites cookie": [SPRITES_COOKIE],
            "unknown secret": [f"{SPRITES_COOKIE}; {SESSION_COOKIE}={GOOD}"],
            "malformed secret": [f"{SESSION_COOKIE}=not a secret!"],
            "empty secret": [f"{SESSION_COOKIE}="],
            "duplicate session cookie": [f"{SESSION_COOKIE}={secret}; {SESSION_COOKIE}={GOOD}"],
            "duplicate across headers": [f"{SESSION_COOKIE}={secret}", f"{SESSION_COOKIE}={secret}"],
            "over the overall cap": [f"{SESSION_COOKIE}={secret}; big=" + "x" * MAX_COOKIE_HEADER],
        }
        for name, values in cases.items():
            with self.subTest(name):
                self.assertEqual(self.raw_get("/echo", values), 401)
        self.assertEqual(self.raw_get("/echo", [f"{SESSION_COOKIE}={secret}"]), 200)


class TestParser(unittest.TestCase):
    def test_foreign_junk_never_hides_one_valid_session_cookie(self) -> None:
        r = random.Random(213)
        alphabet = "".join(chr(c) for c in range(0x20, 0x7F) if chr(c) != ";") + "é\x01\t"
        for _ in range(2000):
            junk = ["".join(r.choice(alphabet) for _ in range(r.randint(0, 40))) for _ in range(r.randint(0, 8))]
            junk = [j for j in junk if SESSION_COOKIE not in j]
            parts = junk[:]
            parts.insert(r.randint(0, len(parts)), f"{SESSION_COOKIE}={GOOD}")
            header = r.choice(["; ", ";", " ; "]).join(parts)
            self.assertEqual(session_secret_from_cookie_header(header), GOOD, repr(header))

    def test_list_of_headers_and_cap(self) -> None:
        self.assertEqual(session_secret_from_cookie_header(["a=b", f"{SESSION_COOKIE}={GOOD}"]), GOOD)
        self.assertIsNone(session_secret_from_cookie_header([]))
        self.assertIsNone(session_secret_from_cookie_header(None))
        near = f"{SESSION_COOKIE}={GOOD}; pad="
        fits = near + "x" * (MAX_COOKIE_HEADER - len(near))
        self.assertEqual(session_secret_from_cookie_header(fits), GOOD)
        self.assertIsNone(session_secret_from_cookie_header(fits + "x"))


class TestAccessLog(GatewayCase):
    def setUp(self) -> None:
        super().setUp()
        self.lines: list[str] = []
        self.gw.access_log = self.lines.append

    def test_one_line_per_request_with_status_and_cookie_flags_and_no_values(self) -> None:
        code = self.gw.store.create_invite("gina", 7)
        status, headers, _ = self.req("GET", f"/i/{code}")
        secret = re.match(rf"{SESSION_COOKIE}=([A-Za-z0-9_-]+);", headers["set-cookie"]).group(1)
        self.req("GET", "/healthz")
        self.assertEqual(self.lines, [], "/i/ and /healthz aren't access-logged")

        def logged(*args: object, **kw: object) -> None:
            # Each line is written after its response, so wait for it before the next request (keeps order).
            n = len(self.lines)
            self.req(*args, **kw)  # type: ignore[arg-type]
            deadline = time.monotonic() + 5
            while len(self.lines) == n and time.monotonic() < deadline:
                time.sleep(0.005)

        logged("GET", "/")
        logged("GET", "/", cookie=GOOD)
        logged("GET", "/", headers={"Cookie": f"{SPRITES_COOKIE}; {SESSION_COOKIE}={secret}"})
        logged("GET", "/echo", cookie=secret)
        logged("GET", "/gw/feedback/pending", cookie=secret)
        logged("GET", "/gw/nope", cookie=secret)
        self.assertEqual(self.lines, [
            "srd-gateway access: route=root status=401 session_cookie=n valid=n",
            "srd-gateway access: route=root status=401 session_cookie=y valid=n",
            "srd-gateway access: route=root status=404 session_cookie=y valid=y",  # the fake child's own 404 for /
            "srd-gateway access: route=app status=200 session_cookie=y valid=y",
            "srd-gateway access: route=gw status=200 session_cookie=y valid=y",
            "srd-gateway access: route=gw status=404 session_cookie=y valid=y",
        ])
        blob = "\n".join(self.lines)
        for value in (secret, code, GOOD, "sprite_auth", "echo"):
            self.assertNotIn(value, blob)


if __name__ == "__main__":
    unittest.main()
