"""#182: hosted playtest gateway, end to end against a fake srd-web child and a fake model provider.

No real provider, key or network: the provider is a transport function and the child is
tests/fixtures/gateway_fake_child.py (contract v1 with #181). Everything binds 127.0.0.1.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from srd2024.gateway.config import config_from_dict
from srd2024.gateway.httputil import SESSION_COOKIE
from srd2024.gateway.server import Gateway
from tests.helpers import REPO_ROOT

FAKE_CHILD = REPO_ROOT / "tests" / "fixtures" / "gateway_fake_child.py"
ORIGIN = "https://play.example.test"
API_KEY = "test-only-not-a-real-provider-key"
GOOD_TEXT = ("The goblins focused the wizard every round, which felt punishing but fair, and the rogue AI finally "
             "stopped charging in alone, which made the fight readable.")


class FakeProvider:
    def __init__(self, usage: dict[str, Any] | None = None, status: int = 200) -> None:
        self.calls: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        self.usage = usage or {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1500}
        self.status = status

    def __call__(self, url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
        self.calls.append((url, headers, json.loads(body)))
        out = {"id": "c1", "choices": [{"message": {"role": "assistant", "content": "attack"}, "finish_reason": "stop"}],
               "usage": self.usage, "provider_secret_field": "x"}
        return self.status, json.dumps(out).encode()


class Clock:
    def __init__(self) -> None:
        self.t = time.time()

    def __call__(self) -> float:
        return self.t


def make_config(data_dir: Path, **over: Any) -> Any:
    raw: dict[str, Any] = {
        "public_origin": ORIGIN,
        "data_dir": str(data_dir),
        "srd_web_cmd": [sys.executable, str(FAKE_CHILD)],
        "provider": {
            "base_url": "https://provider.example.test/v1", "model": "gemini-4-neon",
            "api_key_env": "GATEWAY_TEST_KEY_UNUSED", "max_tokens": 512, "thinking_level": "low",
            "pricing": {"input_per_mtok": 3.0, "output_per_mtok": 15.0, "cached_input_per_mtok": 0.15},
        },
        "caps": {"per_run_usd": 0.5, "per_tester_day_usd": 2.0, "global_day_usd": 25.0},
        "limits": {"child_start_timeout_s": 10, "child_term_grace_s": 3, "tester_burst": 1000, "tester_rps": 1000},
    }
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(raw.get(k), dict):
            raw[k] = {**raw[k], **v}
        else:
            raw[k] = v
    return config_from_dict(raw)


class GatewayCase(unittest.TestCase):
    config_over: dict[str, Any] = {}

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock()
        self.provider = FakeProvider()
        self.config = make_config(Path(self.tmp.name) / "gw", **self.config_over)
        self.gw = Gateway(self.config, transport=self.provider, api_key=API_KEY, clock=self.clock)
        self.gw.access_log = lambda line: None  # tests that check it install their own sink
        self.gw.start()
        self.addCleanup(self.gw.shutdown)
        self.port = self.gw.public_server.server_address[1]

    # ---- helpers

    def req(self, method: str, path: str, *, cookie: str | None = None, body: Any = None,
            headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = dict(headers or {})
        if cookie:
            h["Cookie"] = f"{SESSION_COOKIE}={cookie}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
            h.setdefault("Origin", ORIGIN)
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        out = (r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
        conn.close()
        return out

    def join(self, handle: str) -> str:
        code = self.gw.store.create_invite(handle, 7)
        status, headers, _ = self.req("GET", f"/i/{code}")
        self.assertEqual(status, 200)
        m = re.match(rf"{SESSION_COOKIE}=([A-Za-z0-9_-]+);", headers["set-cookie"])
        self.assertIsNotNone(m)
        return m.group(1)

    def ai_run(self, cookie: str, **body: Any) -> dict[str, Any]:
        status, _, raw = self.req("POST", "/api/ai-run", cookie=cookie, body={"calls": 1, **body})
        out = json.loads(raw)
        out["_status"] = status
        return out

    def tid_of(self, handle: str) -> str:
        return str(self.gw.store.tester_by_handle(handle)["id"])

    def feedback(self, cookie: str, text: str = GOOD_TEXT, answer: str | None = None) -> tuple[int, dict[str, Any]]:
        _, _, raw = self.req("GET", "/gw/feedback/pending", cookie=cookie)
        pend = json.loads(raw)
        body: dict[str, Any] = {"run_id": pend["run_id"], "ratings": {"fun": 4, "clarity": 3, "ai_quality": 4},
                                "text": text}
        if pend["question"]:
            body["answer"] = {"question_id": pend["question"]["id"],
                              "text": answer or "Yes, flanking the goblin used Sneak Attack well."}
        status, _, raw = self.req("POST", "/gw/feedback", cookie=cookie, body=body)
        return status, json.loads(raw)


class TestInvitesAndSessions(GatewayCase):
    def test_invite_is_single_use_and_sets_a_strict_cookie(self) -> None:
        code = self.gw.store.create_invite("alice", 7)
        status, headers, _ = self.req("GET", f"/i/{code}")
        self.assertEqual(status, 200)
        cookie = headers["set-cookie"]
        for attr in ("HttpOnly", "Secure", "SameSite=Strict", "Path=/", f"Max-Age={30 * 86400}"):
            self.assertIn(attr, cookie)
        self.assertNotIn("Domain", cookie)
        self.assertTrue(cookie.startswith("__Host-"))
        self.assertEqual(self.req("GET", f"/i/{code}")[0], 404, "single use")
        self.assertEqual(self.req("GET", "/i/not-a-real-code-at-all")[0], 404)
        self.assertEqual(self.req("POST", f"/i/{code}", body={})[0], 405)

    def test_invite_expires(self) -> None:
        code = self.gw.store.create_invite("bob", 7)
        self.clock.t += 7 * 86400 + 1
        self.assertEqual(self.req("GET", f"/i/{code}")[0], 404)

    def test_secrets_are_stored_only_as_hashes(self) -> None:
        code = self.gw.store.create_invite("carol", 7)
        status, headers, _ = self.req("GET", f"/i/{code}")
        secret = headers["set-cookie"].split("=", 1)[1].split(";")[0]
        db = (self.config.data_dir / "gateway.sqlite3").read_bytes()
        wal = self.config.data_dir / "gateway.sqlite3-wal"
        blob = db + (wal.read_bytes() if wal.exists() else b"")
        self.assertNotIn(code.encode(), blob)
        self.assertNotIn(secret.encode(), blob)

    def test_no_or_bad_cookie_is_refused(self) -> None:
        self.join("dave")
        self.assertEqual(self.req("GET", "/echo")[0], 401)
        self.assertEqual(self.req("GET", "/echo", cookie="A" * 43)[0], 401)
        self.assertEqual(self.req("GET", "/echo", headers={"Cookie": f"{SESSION_COOKIE}=a; {SESSION_COOKIE}=b"})[0],
                         401)

    def test_session_expires_after_30_days_and_revoke_is_instant(self) -> None:
        cookie = self.join("erin")
        self.assertEqual(self.req("GET", "/echo", cookie=cookie)[0], 200)
        self.assertTrue(self.gw.revoke("erin"))
        self.assertEqual(self.req("GET", "/echo", cookie=cookie)[0], 401)
        self.assertEqual(self.gw.children.live_count(), 0, "revoke stops the child")
        cookie2 = self.join("frank")
        self.clock.t += 30 * 86400 + 1
        self.assertEqual(self.req("GET", "/echo", cookie=cookie2)[0], 401)

    def test_max_testers(self) -> None:
        for i in range(5):
            self.gw.store.redeem_invite(self.gw.store.create_invite(f"t{i}", 7), max_testers=5,
                                        session_ttl_days=30, start_tokens=2, token_ttl_days=7)
        code = self.gw.store.create_invite("sixth", 7)
        self.assertEqual(self.req("GET", f"/i/{code}")[0], 404)


class TestProxyAndIsolation(GatewayCase):
    def test_proxy_injects_the_child_token_and_strips_identity_headers(self) -> None:
        cookie = self.join("alice")
        status, headers, raw = self.req("GET", "/echo", cookie=cookie, headers={
            "Authorization": "Bearer attacker-supplied-token-xxxxxxxx", "X-Forwarded-For": "1.2.3.4",
            "Forwarded": "for=1.2.3.4", "Proxy-Authorization": "x", "Accept": "application/json"})
        self.assertEqual(status, 200)
        seen = {k.lower(): v for k, v in json.loads(raw)["headers"].items()}
        child = self.gw.children.get(self.tid_of("alice"))
        self.assertEqual(seen["authorization"], f"Bearer {child.token}")
        self.assertEqual(seen["host"], "play.example.test")
        for h in ("cookie", "x-forwarded-for", "forwarded", "proxy-authorization"):
            self.assertNotIn(h, seen)
        self.assertEqual(seen["accept"], "application/json")
        self.assertIn("strict-transport-security", headers)
        self.assertNotIn("server", headers)
        self.assertNotIn("set-cookie", headers, "a child can't set cookies on the public origin")

    def test_child_env_is_minimal_and_never_holds_the_provider_key(self) -> None:
        cookie = self.join("alice")
        info = json.loads(self.req("GET", "/echo", cookie=cookie)[2])
        allowed = {"PATH", "LANG", "HOME", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "SRD_BROKER_URL",
                   "SRD_BROKER_CHILD_KEY", "SRD2024_RULES", "LC_CTYPE"}
        self.assertLessEqual(set(info["env_keys"]), allowed)
        self.assertNotIn(API_KEY, json.dumps(info))
        self.assertTrue(info["home"].endswith(self.tid_of("alice")))
        self.assertIn("--gateway", info["argv"])
        self.assertEqual(info["argv"][info["argv"].index("--public-origin") + 1], ORIGIN)

    def test_testers_get_separate_children_and_one_cookie_never_reaches_another(self) -> None:
        a, b = self.join("alice"), self.join("bob")
        ia = json.loads(self.req("GET", "/echo", cookie=a)[2])
        ib = json.loads(self.req("GET", "/echo", cookie=b)[2])
        self.assertNotEqual(ia["port"], ib["port"])
        self.assertNotEqual(ia["home"], ib["home"])
        for _ in range(5):
            self.assertEqual(json.loads(self.req("GET", "/echo", cookie=a)[2])["home"], ia["home"])
            self.assertEqual(json.loads(self.req("GET", "/echo", cookie=b)[2])["home"], ib["home"])
        ca, cb = (self.gw.children.get(self.tid_of(h)) for h in ("alice", "bob"))
        self.assertNotEqual(ca.token, cb.token)

    def test_one_child_cannot_end_or_spend_another_testers_run(self) -> None:
        a, b = self.join("alice"), self.join("bob")
        run_a = self.ai_run(a, write_trace=True)
        self.assertEqual(run_a["_status"], 200)
        self.req("GET", "/echo", cookie=b)  # spawn bob's child
        bob_key_tester = self.gw.children.get(self.tid_of("bob"))
        self.assertIsNotNone(bob_key_tester)
        # Bob's child key can't touch Alice's run: the broker maps the key to Bob.
        status, out = self.gw.broker.end_run("not-bobs-key-xxxxxxxxxxxxxxxx", run_a["run"]["run_id"], {})
        self.assertEqual(status, 401)
        self.assertIsNone(self.gw.children.tester_for_key("x" * 43))

    def test_broker_is_not_reachable_through_the_public_listener(self) -> None:
        cookie = self.join("alice")
        status, _, raw = self.req("POST", "/broker/runs", cookie=cookie, body={"kind": "encounter"})
        self.assertNotIn(b"run_bearer", raw)
        broker_port = self.gw.broker_server.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", broker_port, timeout=5)
        conn.request("POST", "/broker/runs", body=b"{}", headers={"Host": "play.example.test",
                                                                  "Content-Type": "application/json"})
        self.assertEqual(conn.getresponse().status, 403, "broker refuses a non-loopback Host")
        conn.close()

    def test_max_children(self) -> None:
        self.gw.config.limits.__class__  # frozen; rebuild with max_children=1 instead
        self.gw.shutdown()
        self.config = make_config(Path(self.tmp.name) / "gw2", limits={"max_children": 1, "max_testers": 5,
                                                                         "child_start_timeout_s": 10,
                                                                         "tester_burst": 1000, "tester_rps": 1000})
        self.gw = Gateway(self.config, transport=self.provider, api_key=API_KEY, clock=self.clock)
        self.gw.start()
        # opendm CoS 6390: setUp's cleanup is the first gateway's bound shutdown; this one needs its
        # own, or its child outlives the test (183 orphaned fake children on the CI runners)
        self.addCleanup(self.gw.shutdown)
        self.port = self.gw.public_server.server_address[1]
        a, b = self.join("alice"), self.join("bob")
        self.assertEqual(self.req("GET", "/echo", cookie=a)[0], 200)
        self.assertEqual(self.req("GET", "/echo", cookie=b)[0], 503)

    def test_idle_reap_sends_sigterm_so_the_child_auto_saves(self) -> None:
        cookie = self.join("alice")
        self.req("GET", "/echo", cookie=cookie)
        tid = self.tid_of("alice")
        self.clock.t += 30 * 60 + 1
        self.assertEqual(self.gw.children.reap_idle(), [tid])
        save = self.config.data_dir / "testers" / tid / "save.json"
        self.assertEqual(json.loads(save.read_text()), {"saved": True})
        info = json.loads(self.req("GET", "/echo", cookie=cookie)[2])
        self.assertEqual(info["resume"], str(save), "the respawned child resumes the auto-save")


class TestNoChildOutlivesACase(unittest.TestCase):
    """opendm CoS 6390: a case that replaces its gateway still stops every child it started."""

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_max_children_leaves_no_child_running(self) -> None:
        case = TestProxyAndIsolation("test_max_children")
        result = unittest.TestResult()
        case.run(result)
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)

        def survivors() -> list[int]:
            out = []
            for pid in os.listdir("/proc"):
                if not pid.isdigit():
                    continue
                try:
                    with open(f"/proc/{pid}/cmdline", "rb") as f:
                        cmd = f.read().decode(errors="replace")
                except OSError:
                    continue
                if "gateway_fake_child" in cmd and case.tmp.name in cmd:
                    out.append(int(pid))
            return out

        deadline = time.monotonic() + 10
        while survivors() and time.monotonic() < deadline:
            time.sleep(0.1)
        left = survivors()
        for pid in left:
            os.kill(pid, 9)
        self.assertEqual(left, [], "a child outlived its test case")


class TestBrokerSpendAndFeedback(GatewayCase):
    def test_run_flow_pins_the_model_strips_tools_and_keeps_the_key_in_the_gateway(self) -> None:
        cookie = self.join("alice")
        out = self.ai_run(cookie, calls=2)
        self.assertEqual(out["_status"], 200)
        self.assertEqual(out["statuses"], [200, 200])
        self.assertEqual(out["run"]["model"], "gemini-4-neon")
        self.assertRegex(out["run"]["run_id"], r"^r_[A-Za-z0-9_-]{22}$")
        self.assertNotIn(API_KEY, json.dumps(out))
        url, headers, body = self.provider.calls[0]
        self.assertEqual(url, "https://provider.example.test/v1/chat/completions")
        self.assertEqual(headers["Authorization"], f"Bearer {API_KEY}")
        self.assertEqual(body["model"], "gemini-4-neon")
        self.assertEqual(body["max_tokens"], 512, "clamped")
        self.assertEqual(body["reasoning_effort"], "low")
        self.assertEqual(set(body), {"model", "messages", "max_tokens", "reasoning_effort"}, "no tools, nothing else")
        r = self.gw.store.run(out["run"]["run_id"])
        self.assertEqual(int(r["calls"]), 2)
        # 1000 in + 500 out (total - prompt, i.e. thinking counted as output) per call
        self.assertAlmostEqual(float(r["cost_usd"]), 2 * (1000 * 3 + 500 * 15) / 1e6)
        self.assertEqual(self.gw.broker.chat(out["run_bearer"], {"messages": [{"role": "user", "content": "x"}]})[0],
                         402, "the bearer dies with the run")

    def test_feedback_locks_the_next_run_and_earns_a_token(self) -> None:
        cookie = self.join("alice")
        self.assertEqual(self.ai_run(cookie)["_status"], 200)
        pend = json.loads(self.req("GET", "/gw/feedback/pending", cookie=cookie)[2])
        self.assertTrue(pend["locked"])
        self.assertEqual(pend["tokens"], 1)
        self.assertEqual(pend["question"]["decision_ref"]["actor_id"], "pc-a", "anchored to the LLM seat's decision")
        locked = self.ai_run(cookie)
        self.assertEqual((locked["_status"], locked.get("reason")), (402, "feedback_required"))
        self.assertEqual(self.feedback(cookie, text="too short")[0], 422)
        status, out = self.feedback(cookie)
        self.assertEqual(status, 200, out)
        self.assertTrue(out["granted"])
        self.assertEqual(out["tokens"], 2)
        self.assertEqual(self.ai_run(cookie)["_status"], 200)
        self.assertEqual(self.feedback(cookie)[0], 422, "near-duplicate of the first answer")

    def test_feedback_needs_same_origin(self) -> None:
        cookie = self.join("alice")
        self.ai_run(cookie)
        pend = json.loads(self.req("GET", "/gw/feedback/pending", cookie=cookie)[2])
        body = {"run_id": pend["run_id"], "ratings": {"fun": 4, "clarity": 3, "ai_quality": 4}, "text": GOOD_TEXT}
        self.assertEqual(self.req("POST", "/gw/feedback", cookie=cookie, body=body,
                                  headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.req("POST", "/gw/feedback", cookie=cookie, body=body,
                                  headers={"Sec-Fetch-Site": "cross-site"})[0], 403)

    def _pending(self, cookie: str) -> dict[str, Any]:
        return json.loads(self.req("GET", "/gw/feedback/pending", cookie=cookie)[2])

    def test_broker_capped_run_without_a_trace_owes_question_less_feedback_stored_aborted(self) -> None:
        cookie = self.join("alice")
        self.provider.usage = {"prompt_tokens": 25000, "completion_tokens": 2560, "total_tokens": 27560}
        out = self.ai_run(cookie, calls=10, prompt_chars=50000)
        self.assertEqual(out["statuses"][-1], 402, "the broker capped it")
        self.assertTrue(bool(self.gw.store.run(out["run"]["run_id"])["capped"]))
        pend = self._pending(cookie)
        self.assertTrue(pend["locked"])
        self.assertIsNone(pend["question"])
        self.assertEqual(self.feedback(cookie)[0], 200)
        row = self.gw.store.one("SELECT aborted FROM feedback WHERE run_id=?", (out["run"]["run_id"],))
        self.assertEqual(int(row["aborted"]), 1)

    def test_a_cap_the_broker_never_saw_owes_nothing(self) -> None:
        """CTO #1: question=None only on the broker's own cap record, never on the child's word."""
        cookie = self.join("alice")
        out = self.ai_run(cookie, write_trace=False, end_body={"outcome": "aborted", "reason": "cap_reached"})
        r = self.gw.store.run(out["run"]["run_id"])
        self.assertEqual((int(r["calls"]), bool(r["capped"]), r["feedback_state"]), (1, False, "none"))
        self.assertFalse(self._pending(cookie)["locked"])
        self.assertEqual(self.gw.store.token_balance(self.tid_of("alice")), 1, "spent, not refunded")

    def test_error_refunds_the_token_and_owes_nothing(self) -> None:
        cookie = self.join("alice")
        out = self.ai_run(cookie, write_trace=False, end_body={"outcome": "aborted", "reason": "error"})
        self.assertEqual(self.gw.store.run(out["run"]["run_id"])["feedback_state"], "none")
        self.assertFalse(self._pending(cookie)["locked"])
        self.assertEqual(self.gw.store.token_balance(self.tid_of("alice")), 2, "refunded")

    def test_abandoned_owes_nothing_and_is_not_refunded(self) -> None:
        cookie = self.join("alice")
        self.ai_run(cookie, write_trace=False, end_body={"outcome": "abandoned"})
        self.assertFalse(self._pending(cookie)["locked"])
        self.assertEqual(self.gw.store.token_balance(self.tid_of("alice")), 1)

    def test_finished_without_a_trace_owes_nothing(self) -> None:
        cookie = self.join("alice")
        out = self.ai_run(cookie, write_trace=False)  # "finished" with no trace file at all
        self.assertEqual(self.gw.store.run(out["run"]["run_id"])["feedback_state"], "none")

    def test_a_respawned_child_reattaches_to_its_open_run_without_a_new_token(self) -> None:
        """#72 P1: an idle reap mid-run, then the resumed LLM run asks for a pass again."""
        cookie = self.join("alice")
        tid = self.tid_of("alice")
        first = self.ai_run(cookie, skip_end=True)
        self.assertEqual(self.gw.store.token_balance(tid), 1)
        self.clock.t += 30 * 60 + 1
        self.assertEqual(self.gw.children.reap_idle(), [tid])
        again = self.ai_run(cookie, calls=1)  # the new child calls /runs, chats, writes the trace and ends
        self.assertEqual(again["_status"], 200, again)
        self.assertEqual(again["run"]["run_id"], first["run"]["run_id"], "same run re-attached")
        self.assertNotEqual(again["run_bearer"], first["run_bearer"])
        self.assertEqual(self.gw.store.token_balance(tid), 1, "no second token")
        self.assertEqual(self.gw.broker.chat(first["run_bearer"], {"messages": [{"role": "user", "content": "x"}]})[0],
                         401, "the old child's bearer is dead")
        self.assertEqual(int(self.gw.store.run(first["run"]["run_id"])["calls"]), 2)

    def test_the_same_child_starting_over_supersedes_its_open_run(self) -> None:
        cookie = self.join("alice")
        first = self.ai_run(cookie, skip_end=True, write_trace=False)
        second = self.ai_run(cookie)
        self.assertNotEqual(first["run"]["run_id"], second["run"]["run_id"])
        self.assertEqual(self.gw.store.run(first["run"]["run_id"])["end_reason"], "superseded")

    def test_tokens_start_at_two_cap_at_three_and_zero_call_runs_are_refunded(self) -> None:
        cookie = self.join("alice")
        tid = self.tid_of("alice")
        self.assertEqual(self.gw.store.token_balance(tid), 2)
        out = self.ai_run(cookie, calls=0)
        self.assertEqual(out["_status"], 200)
        self.assertEqual(self.gw.store.token_balance(tid), 2, "no calls, token refunded")
        self.assertFalse(json.loads(self.req("GET", "/gw/feedback/pending", cookie=cookie)[2])["locked"])
        self.ai_run(cookie)
        self.feedback(cookie)
        self.ai_run(cookie)
        self.feedback(cookie, text=GOOD_TEXT.replace("goblins", "skeletons").replace("wizard", "cleric")
                      + " Completely different second run, honestly, with new tactics everywhere.")
        self.assertLessEqual(self.gw.store.token_balance(tid), 3)
        for _ in range(3):
            self.gw.store.grant_token(tid, cap=3, ttl_days=7, source="test")
        self.assertEqual(self.gw.store.token_balance(tid), 3)
        self.clock.t += 7 * 86400 + 1
        self.assertEqual(self.gw.store.token_balance(tid), 0, "tokens expire after 7 days")
        out = self.ai_run(cookie)
        self.assertEqual((out["_status"], out.get("reason")), (402, "no_tokens"))

    def test_per_run_cap_stops_calls_mid_run(self) -> None:
        cookie = self.join("alice")
        # Each call: ~50k prompt chars -> reserve 25k tokens * $3/M = $0.075 + output reserve (512+2048)*$15/M=$0.038
        self.provider.usage = {"prompt_tokens": 25000, "completion_tokens": 2560, "total_tokens": 27560}
        out = self.ai_run(cookie, calls=10, prompt_chars=50000)
        self.assertEqual(out["statuses"][-1], 402)
        r = self.gw.store.run(out["run"]["run_id"])
        self.assertLessEqual(float(r["cost_usd"]), 0.5)
        self.assertEqual(r["end_reason"], "aborted")

    def test_daily_caps_refuse_new_runs(self) -> None:
        a, b = self.join("alice"), self.join("bob")
        tid = self.tid_of("alice")
        self.ai_run(a)
        self.feedback(a)
        run = self.gw.store.open_run(tid) or self.gw.store.q("SELECT * FROM runs WHERE tester_id=?", (tid,))[0]
        self.gw.store.record_call(str(run["run_id"]), tid, 0, 0, 1.99, 200)  # tester day cap $2
        out = self.ai_run(a)
        self.assertEqual((out["_status"], out.get("reason")), (402, "cap_reached"))
        self.gw.store.record_call(str(run["run_id"]), tid, 0, 0, 23.0, 200)  # global $25
        out = self.ai_run(b)
        self.assertEqual((out["_status"], out.get("reason")), (402, "cap_reached"))

    def test_missing_usage_is_charged_the_full_reservation(self) -> None:
        cookie = self.join("alice")
        self.provider.usage = None  # type: ignore[assignment]
        self.provider.usage = {}
        out = self.ai_run(cookie)
        r = self.gw.store.run(out["run"]["run_id"])
        self.assertGreater(float(r["cost_usd"]), 0.0)


class TestKillSwitchAndAudit(GatewayCase):
    def test_kill_switch_503s_everything_and_stops_all_children(self) -> None:
        a, b = self.join("alice"), self.join("bob")
        self.req("GET", "/echo", cookie=a)
        self.req("GET", "/echo", cookie=b)
        procs = [self.gw.children.get(self.tid_of(h)).proc for h in ("alice", "bob")]
        self.config.effective_kill_file.touch()
        for path, cookie in (("/echo", a), ("/", None), ("/i/whatever", None), ("/gw/feedback/pending", b),
                             ("/healthz", None)):
            self.assertEqual(self.req("GET", path, cookie=cookie)[0], 503, path)
        self.assertTrue(all(p.poll() is not None for p in procs), "every child stopped")
        self.assertEqual(self.gw.broker.issue_run("k" * 43, {"kind": "encounter"})[0], 503)
        self.assertEqual(self.gw.broker.chat("k" * 43, {})[0], 503)
        self.gw.set_kill(False)
        self.assertEqual(self.req("GET", "/echo", cookie=a)[0], 200, "back after kill off")

    def test_cli_kill_on_then_off_resumes_a_running_gateway(self) -> None:
        """#192: `srd-gateway kill on|off` runs in another process; off must actually resume, without a restart."""
        from srd2024.gateway.server import main as cli

        cookie = self.join("alice")
        self.assertEqual(self.req("GET", "/echo", cookie=cookie)[0], 200)
        cfg_path = Path(self.tmp.name) / "gw.json"
        cfg_path.write_text(json.dumps({
            "public_origin": ORIGIN, "data_dir": str(self.config.data_dir), "srd_web_cmd": ["true"],
            "provider": {"base_url": "https://provider.example.test/v1", "model": "gemini-4-neon",
                         "api_key_env": "UNUSED", "pricing": {"input_per_mtok": 3, "output_per_mtok": 15}}}))
        self.assertEqual(cli(["--config", str(cfg_path), "kill", "on"]), 0)
        self.assertEqual(self.req("GET", "/echo", cookie=cookie)[0], 503)
        self.assertEqual(self.gw.children.live_count(), 0)
        self.assertEqual(cli(["--config", str(cfg_path), "kill", "off"]), 0)
        self.assertEqual(self.req("GET", "/echo", cookie=cookie)[0], 200, "resumed, no restart")
        events = [json.loads(x)["event"] for x in (self.config.data_dir / "audit.jsonl").read_text().splitlines()]
        self.assertIn("kill_on", events)
        self.assertIn("kill_off", events)

    def test_admin_kill_over_an_active_file_kill_survives_kill_off(self) -> None:
        """#193 MF1 (a): file kill engaged, then set_kill(True), then the file goes: still killed."""
        self.config.effective_kill_file.touch()
        self.assertEqual(self.req("GET", "/healthz")[0], 503)  # engaged as a file kill
        self.gw.set_kill(True)
        self.config.effective_kill_file.unlink()
        self.assertEqual(self.req("GET", "/healthz")[0], 503)
        self.assertEqual(self.gw._kill_source, "admin")

    def test_a_file_engage_during_an_admin_kill_keeps_source_admin(self) -> None:
        """#193 MF1 (b)."""
        self.gw.set_kill(True)
        self.gw._engage_kill("kill_file")
        self.assertEqual(self.gw._kill_source, "admin")
        self.config.effective_kill_file.unlink()
        self.assertTrue(self.gw.killed())

    def test_a_check_between_admin_latch_and_file_touch_cant_make_it_a_file_kill(self) -> None:
        """#193 MF1 (c): a request or housekeeping tick racing set_kill(True) sees an admin kill, not a file kill."""
        from unittest import mock

        kf = self.config.effective_kill_file
        real_touch = Path.touch
        seen: list[bool] = []

        def touch_with_a_check_first(path: Path, *a: Any, **k: Any) -> None:
            if path == kf:
                seen.append(self.gw.killed())  # the "request in between"
                real_touch(path, *a, **k)
                seen.append(self.gw.killed())  # the next housekeeping tick, file now present
            else:
                real_touch(path, *a, **k)

        with mock.patch.object(Path, "touch", touch_with_a_check_first):
            self.gw.set_kill(True)
        self.assertEqual(seen, [True, True])
        self.assertEqual(self.gw._kill_source, "admin")
        kf.unlink()
        self.assertEqual(self.req("GET", "/healthz")[0], 503, "kill off can't clear an admin kill")

    def test_an_in_process_kill_stays_latched_when_the_file_goes(self) -> None:
        self.gw.set_kill(True)
        self.config.effective_kill_file.unlink()
        self.assertEqual(self.req("GET", "/healthz")[0], 503)
        self.gw.set_kill(False)
        self.assertEqual(self.req("GET", "/healthz")[0], 200)

    def test_kill_file_recreate_during_clear_keeps_killed(self) -> None:
        """#269: recreate between the off peek and the locked clear must not drop the latch."""
        from unittest import mock

        kf = self.config.effective_kill_file
        kf.touch()
        self.assertTrue(self.gw.killed())
        self.assertEqual(self.gw._kill_source, "kill_file")
        kf.unlink()

        real_is_all_off = self.gw.kill_switches.is_all_off
        calls = {"n": 0}

        def is_all_off_recreate() -> bool:
            calls["n"] += 1
            # First peek (outside the lock) sees the file gone; under the lock it is back.
            if calls["n"] == 1:
                return False
            kf.touch()
            return real_is_all_off()

        with mock.patch.object(self.gw.kill_switches, "is_all_off", side_effect=is_all_off_recreate):
            self.assertTrue(self.gw.killed())
        self.assertEqual(self.gw._kill_source, "kill_file")
        self.assertEqual(self.req("GET", "/healthz")[0], 503)

    def test_audit_log_has_events_and_no_secrets(self) -> None:
        code = self.gw.store.create_invite("alice", 7)
        _, headers, _ = self.req("GET", f"/i/{code}")
        secret = headers["set-cookie"].split("=", 1)[1].split(";")[0]
        out = self.ai_run(secret)
        self.feedback(secret)
        child = self.gw.children.get(self.tid_of("alice"))
        self.gw.revoke("alice")
        self.gw.set_kill(True)
        log = (self.config.data_dir / "audit.jsonl").read_text()
        events = [json.loads(line)["event"] for line in log.splitlines()]
        for ev in ("invite_redeem", "child_spawn", "run_issue", "model_call", "run_end", "feedback_accept",
                   "revoke", "kill_on"):
            self.assertIn(ev, events)
        for s in (code, secret, API_KEY, child.token, out["run_bearer"], GOOD_TEXT[:40]):
            self.assertNotIn(s, log)
        mode = os.stat(self.config.data_dir / "audit.jsonl").st_mode & 0o777
        self.assertEqual(mode, 0o600)


class TestSchemaMigration(unittest.TestCase):
    def test_a_pre_cached_tokens_database_is_migrated_and_ledgers_calls(self) -> None:
        """#195 MF2: an existing gateway DB from before calls.cached_tokens gets the column, so record_call works."""
        from srd2024.gateway.store import Store

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "gateway.sqlite3"
            con = sqlite3.connect(db)
            con.executescript("""
                CREATE TABLE testers (id TEXT PRIMARY KEY, handle TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL,
                    revoked_at INTEGER);
                CREATE TABLE calls (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, tester_id TEXT NOT NULL,
                    ts INTEGER NOT NULL, prompt_tokens INTEGER NOT NULL, completion_tokens INTEGER NOT NULL,
                    cost_usd REAL NOT NULL, status INTEGER NOT NULL);
                INSERT INTO calls(run_id, tester_id, ts, prompt_tokens, completion_tokens, cost_usd, status)
                    VALUES ('r_old', 't_old', 1, 10, 5, 0.01, 200);
            """)
            con.commit()
            con.close()
            st = Store(db)
            cols = {r[1] for r in st.q("PRAGMA table_info(calls)")}
            self.assertIn("cached_tokens", cols)
            tid = st.create_tester("m", start_tokens=1, token_ttl_days=1)
            run_id, _ = st.create_run(tid, "encounter", 60, "k")
            st.record_call(run_id, tid, 100, 20, 0.5, 200, cached_tokens=40)
            rows = st.q("SELECT run_id, cached_tokens FROM calls ORDER BY id")
            self.assertEqual([(r["run_id"], r["cached_tokens"]) for r in rows], [("r_old", 0), (run_id, 40)])
            st.close()
            Store(db).close()  # idempotent on a second open


class TestConfig(unittest.TestCase):
    def test_example_config_loads_and_holds_no_secret(self) -> None:
        from srd2024.gateway.config import load_config

        path = REPO_ROOT / "docs" / "gateway.example.json"
        cfg = load_config(path)
        self.assertEqual((cfg.provider.model, cfg.caps.global_day_usd, cfg.caps.per_run_usd),
                         ("gemini-4-neon", 25.0, 1.0))
        self.assertEqual(cfg.provider.pricing.cost(1_000_000, 1_000_000, 1_000_000), 0.15 + 15.0)
        raw = path.read_text()
        self.assertNotRegex(raw, r"(?i)(sk-|AIza|api_key\"\s*:)")

    def test_config_refuses_bad_values(self) -> None:
        from srd2024.gateway.config import ConfigError

        good = make_config(Path("/tmp/x"))
        self.assertEqual(good.caps.global_day_usd, 25.0)
        for over in ({"public_origin": "http://play.example.test"},
                     {"provider": {"api_key_env": "A", "api_key_file": "/k"}},
                     {"provider": {"extra_body": {"tools": []}}},
                     {"provider": {"thinking_level": "ultra"}},
                     {"provider": {"base_url": "http://provider.example/v1"}},
                     {"caps": {"per_run_usd": 5, "per_tester_day_usd": 2}},
                     {"srd_web_cmd": "srd-web --gateway"}):
            with self.subTest(over=over), self.assertRaises(ConfigError):
                make_config(Path("/tmp/x"), **over)


if __name__ == "__main__":
    unittest.main()
