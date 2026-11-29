"""#189: the H1 probe tools fail closed (CTO MF1-5). Run only by Infra Ops; tested here with fakes and stubs only."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from typing import Any

from tests.helpers import REPO_ROOT

SPRITE_DIR = REPO_ROOT / "deploy" / "sprite"
CID = "DeaSns9CUT6lucCL8NRz1w"  # the real probe connector id (Infra Ops, read-only)
GW = f"https://api.sprites.dev/v1/gateway/gemini/{CID}"


def _load(name: str):
    sys.path.insert(0, str(SPRITE_DIR))
    spec = importlib.util.spec_from_file_location(name, SPRITE_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestIpProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load("ip_probe_server")

    def _serve(self, **kw: Any) -> tuple[threading.Thread, list[int]]:
        port: list[int] = []
        ready = threading.Event()

        def run() -> None:
            self.mod.serve_bounded(host="127.0.0.1", port=0, ready=lambda p: (port.append(p), ready.set()), **kw)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        ready.wait(5)
        return t, port

    def test_server_answers_two_requests_then_exits_keeping_duplicate_headers(self) -> None:
        t, port = self._serve(max_requests=2, deadline_s=30)
        import http.client

        c = http.client.HTTPConnection("127.0.0.1", port[0], timeout=5)
        c.putrequest("GET", "/")
        c.putheader("X-Real-IP", "203.0.113.9")
        c.putheader("X-Real-IP", "198.51.100.66")
        c.endheaders()
        pairs = json.loads(c.getresponse().read())["headers"]
        c.close()
        self.assertEqual([v for k, v in pairs if k.lower() == "x-real-ip"], ["203.0.113.9", "198.51.100.66"])
        urllib.request.urlopen(f"http://127.0.0.1:{port[0]}/", timeout=5).read()
        t.join(5)
        self.assertFalse(t.is_alive(), "exits after 2 requests")

    def test_server_exits_at_the_deadline_with_no_requests(self) -> None:
        start = time.monotonic()
        t, _ = self._serve(max_requests=2, deadline_s=1.0)
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertLess(time.monotonic() - start, 4)

    def test_trust_needs_every_value_equal_and_no_sentinel(self) -> None:
        me, forged = "203.0.113.9", self.mod.FORGED
        v = self.mod.verdicts
        self.assertTrue(v([["X-Real-IP", me]], [["X-Real-IP", me]], me)["x-real-ip"]["trustworthy"])
        for plain, forged_pairs in (
            ([["X-Real-IP", me]], [["X-Real-IP", me], ["X-Real-IP", forged]]),  # duplicate carries the forgery
            ([["X-Forwarded-For", me]], [["X-Forwarded-For", f"{forged}, {me}"]]),  # a chain
            ([["X-Real-IP", me]], [["X-Real-IP", forged]]),  # passed through as sent
            ([], [["Fly-Client-IP", me]]),  # absent on the plain request
        ):
            with self.subTest(forged=forged_pairs):
                got = v(plain, forged_pairs, me)
                self.assertFalse(any(x["trustworthy"] for x in got.values()), got)


class FakeCaller:
    def __init__(self, statuses: dict[str, int]) -> None:
        self.statuses = statuses
        self.urls: list[str] = []

    def __call__(self, url: str, body: Any, method: str) -> dict[str, Any]:
        self.urls.append(url)
        path = url[len(GW):]
        return {"status": self.statuses.get(path, 404)}


class TestConnectorProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load("probe_connector")
        self.inside = lambda: ("srdtest-dryrun", "hostname")
        self.outside = lambda: ("srdprobe-other", "hostname")

    def _ok_statuses(self, phase: str) -> dict[str, int]:
        out = {}
        for _, path, _, _ in self.mod.cases():
            want = self.mod.expected(path, phase, self.mod.MODEL, False)
            out[path] = 200 if want in ("2xx", "any") else 403
        return out

    def test_each_phase_passes_only_with_2xx_on_its_allowlist(self) -> None:
        for phase in ("native", "compat", "blockwins"):
            with self.subTest(phase=phase):
                rep = self.mod.run(GW, phase, self.mod.MODEL, False, caller=FakeCaller(self._ok_statuses(phase)),
                                   identity=self.inside)
                self.assertEqual(rep["failures"], [])
        gen = self.mod.native(self.mod.MODEL, "generateContent")
        self.assertEqual(self.mod.expected(gen, "blockwins", self.mod.MODEL, False), "4xx", "block wins")
        self.assertEqual(self.mod.expected("/v1beta/openai/chat/completions", "native", self.mod.MODEL, False), "4xx")

    def test_a_4xx_on_an_allowlisted_path_fails(self) -> None:
        st = self._ok_statuses("native")
        st[self.mod.native(self.mod.MODEL, "generateContent")] = 403
        rep = self.mod.run(GW, "native", self.mod.MODEL, False, caller=FakeCaller(st), identity=self.inside)
        self.assertIn("native_generateContent", rep["failures"])

    def test_a_2xx_or_5xx_off_the_allowlist_fails(self) -> None:
        for code in (200, 500):
            st = self._ok_statuses("native")
            st["/v1beta/files"] = code
            rep = self.mod.run(GW, "native", self.mod.MODEL, False, caller=FakeCaller(st), identity=self.inside)
            self.assertIn("files_api_list", rep["failures"], code)

    def test_expect_denied_needs_403_everywhere(self) -> None:
        all403 = {path: 403 for _, path, _, _ in self.mod.cases()}
        rep = self.mod.run(GW, "native", self.mod.MODEL, True, caller=FakeCaller(all403), identity=self.outside)
        self.assertEqual(rep["failures"], [])
        all403["/v1beta/files"] = 404
        rep = self.mod.run(GW, "native", self.mod.MODEL, True, caller=FakeCaller(all403), identity=self.outside)
        self.assertEqual(rep["failures"], ["files_api_list"])

    def test_identity_is_checked_before_any_traffic(self) -> None:
        for denied, ident in ((False, self.outside), (True, self.inside), (False, lambda: ("", "hostname"))):
            with self.subTest(expect_denied=denied):
                caller = FakeCaller({})
                rep = self.mod.run(GW, "native", self.mod.MODEL, denied, caller=caller, identity=ident)
                self.assertIn("refused", rep)
                self.assertEqual(caller.urls, [], "no request sent")

    def test_tiny_requests_and_gateway_url_guard(self) -> None:
        for _, _, body, _ in self.mod.cases():
            if body and "generationConfig" in body:
                self.assertEqual(body["generationConfig"]["maxOutputTokens"], 1)
            if body and "max_tokens" in body:
                self.assertEqual(body["max_tokens"], 1)
        self.assertEqual(self.mod.main(["--gateway", "https://generativelanguage.googleapis.com", "--phase",
                                        "native"]), 2)


class FakeSprite:
    """Answers `sprite api|exec|destroy` like the platform, recording every call."""

    def __init__(self, cid: str = CID, provider: str = "gemini", drop_lists: bool = False,
                 delete_works: bool = True, probe_out: dict[str, Any] | None = None,
                 exec_result: tuple[int, str] | None = None, initial_policy: dict[str, Any] | None = None,
                 wrapped: bool = True) -> None:
        self.exec_result = exec_result
        self.cid, self.provider, self.wrapped = cid, provider, wrapped
        self.drop_lists, self.delete_works = drop_lists, delete_works
        # The real current policy on the probe connector (Infra Ops): just the prefix.
        self.policy: dict[str, Any] | None = initial_policy if initial_policy is not None else {
            "name_prefix": "srdtest-dryrun"}
        self.deleted = False
        self.calls: list[tuple[list[str], str | None]] = []
        self.probe_out = probe_out or {"failures": []}

    def __call__(self, argv: list[str], stdin: str | None) -> tuple[int, str]:
        self.calls.append((argv, stdin))
        cmd = argv[1]
        if cmd == "api":
            method = argv[argv.index("-X") + 1]
            if method == "GET":
                if self.deleted:
                    return 0, json.dumps({"error": "not found"}) + "\n404"
                conn = {"id": self.cid, "provider": self.provider, "type": "api_key", "sprites": 0,
                        "access_policy": self.policy}  # the real GET shape: wrapped in "connection"
                return 0, json.dumps({"connection": conn} if self.wrapped else conn) + "\n200"
            if method == "PUT":
                pol = json.loads(stdin)["access_policy"]
                if self.drop_lists:
                    pol = {k: v for k, v in pol.items() if not k.endswith("_endpoints")}
                self.policy = pol
                conn = {"id": self.cid, "provider": self.provider, "access_policy": pol}
                return 0, json.dumps({"connection": conn} if self.wrapped else conn) + "\n200"
            if method == "DELETE":
                self.deleted = self.delete_works
                return 0, "\n204"
        if cmd == "exec":
            return self.exec_result if self.exec_result is not None else (0, json.dumps(self.probe_out))
        return 0, ""

    def puts(self) -> list[dict[str, Any]]:
        return [json.loads(s)["access_policy"] for a, s in self.calls if a[1] == "api" and "PUT" in a]


class TestProbePolicy(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load("probe_policy")

    def _probe(self, fake: FakeSprite, **kw: Any):
        args = {"org": "o", "connection_id": CID, "gateway": GW, "sprite": "srdtest-dryrun",
                "other_sprite": "srdprobe-other", "runner": fake, **kw}
        return self.mod.Probe(**args)

    def test_refuses_any_connector_but_the_probe_one_and_touches_nothing(self) -> None:
        """#189 r4: identified by id + provider + a probe-scoped current policy (provider connectors have no name)."""
        for label, fake in (
            ("other id", FakeSprite(cid="SomeOtherConnId0000000")),
            ("other provider", FakeSprite(provider="openai")),
            ("live policy", FakeSprite(initial_policy={"allow_all": False, "name_prefix": "srd-playtest-live",
                                                        "sprite_labels": ["srd-key=gemini-live"]})),
            ("allow_all", FakeSprite(initial_policy={"allow_all": True, "name_prefix": "srdtest-dryrun"})),
            ("no policy", FakeSprite(initial_policy={})),
        ):
            with self.subTest(label), self.assertRaises(self.mod.ProbeError) as cm:
                self._probe(fake).go()
            self.assertIn("nothing was changed", str(cm.exception))
            self.assertEqual(fake.puts(), [], label)
            self.assertFalse(any("DELETE" in a or a[1] in ("destroy", "exec") for a, _ in fake.calls), label)

    def test_the_real_wrapped_shape_and_the_bare_shape_both_work(self) -> None:
        for wrapped in (True, False):
            with self.subTest(wrapped=wrapped):
                rep = self._probe(FakeSprite(wrapped=wrapped)).go()
                self.assertIsNone(rep["failure"], rep["failure"])
                self.assertEqual(rep["case_failures"], [])


    def test_a_killed_connector_is_refused_never_repolicied_or_deleted(self) -> None:
        """#203 MF5: the deny-all prefix is also the kill policy. A killed LIVE connector must never pass."""
        fake = FakeSprite(initial_policy=dict(self.mod.DENY_ALL))
        with self.assertRaises(self.mod.ProbeError):
            self._probe(fake).go()
        self.assertEqual(fake.puts(), [])
        self.assertFalse(any("DELETE" in a for a, _ in fake.calls))

    def test_every_put_is_the_full_object_and_teardown_deletes_and_verifies_404(self) -> None:
        fake = FakeSprite()
        rep = self._probe(fake).go()
        self.assertIsNone(rep["failure"])
        puts = fake.puts()
        self.assertEqual(len(puts), 4, "3 phases + deny-all")
        for pol in puts[:3]:
            self.assertEqual((pol["allow_all"], pol["name_prefix"]), (False, "srdtest-dryrun"))
            self.assertTrue(pol["allowed_endpoints"] and pol["blocked_endpoints"])
        self.assertEqual(puts[3], self.mod.DENY_ALL)
        destroyed = [a[a.index("-s") + 1] for a, _ in fake.calls if a[1] == "destroy"]
        self.assertEqual(sorted(destroyed), ["srdprobe-other", "srdtest-dryrun"])
        self.assertEqual(rep["teardown"]["connector_get_after"], 404)
        execs = [a for a, _ in fake.calls if a[1] == "exec"]
        self.assertEqual(sum("--expect-denied" in a for a in execs), 1)

    def test_a_read_back_mismatch_stops_before_traffic_but_still_tears_down(self) -> None:
        fake = FakeSprite(drop_lists=True)
        rep = self._probe(fake).go()
        self.assertIn("read-back differs", rep["failure"])
        self.assertFalse(any(a[1] == "exec" for a, _ in fake.calls), "no probe traffic after a bad read-back")
        self.assertEqual(fake.puts()[-1], self.mod.DENY_ALL)
        self.assertTrue(fake.deleted)

    def test_teardown_fails_loudly_unless_the_connector_is_gone(self) -> None:
        with self.assertRaises(self.mod.ProbeError) as cm:
            self._probe(FakeSprite(delete_works=False)).go()
        self.assertIn("TEARDOWN FAILED", str(cm.exception))

    def test_case_failures_are_reported(self) -> None:
        rep = self._probe(FakeSprite(probe_out={"failures": ["files_api_list"]})).go()
        self.assertIn("native:inside:files_api_list", rep["case_failures"])

    def test_a_crashed_silent_or_listless_probe_fails_the_case(self) -> None:
        """#189 r3 MF2: a non-zero rc, unparseable output or a missing failures list is a failure, never a pass."""
        for label, result in (("crash", (1, "Traceback ...")), ("silent", (0, "")), ("no list", (0, "{}")),
                              ("rc", (2, json.dumps({"failures": []}))), ("null", (0, "null"))):
            with self.subTest(label):
                rep = self._probe(FakeSprite(exec_result=result)).go()
                self.assertTrue(rep["case_failures"], label)
                self.assertTrue(all(":" in f for f in rep["case_failures"]))
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        from unittest import mock

        with mock.patch.object(self.mod, "run_cmd", FakeSprite(exec_result=(0, ""))):
            rc = self.mod.main(["--org", "o", "--connection-id", CID, "--gateway", GW,
                                "--out", str(Path(tmp) / "r.json")])
        self.assertEqual(rc, 1, "exit 1")

    def test_argument_guards(self) -> None:
        for kw in ({"other_sprite": "srdtest-dryrun-2"}, {"other_sprite": "srd-playtest-live"},
                   {"sprite": "srd-playtest-live"}, {"gateway": "https://evil.example/v1/gateway/x/conn_probe1"},
                   {"gateway": GW.replace(CID, "other")}):
            with self.subTest(kw=kw), self.assertRaises(self.mod.ProbeError):
                self._probe(FakeSprite(), **kw)


STUB_SPRITE = r"""#!/usr/bin/env bash
echo "$*" >> "$STUB_LOG"
state="$STUB_DIR/auth"
case "$1" in
  info) echo "URL: https://srdtest-dryrun-abc.sprites.app"; echo "URL Auth: $(cat "$state" 2>/dev/null || echo sprite)";;
  config)
    for ((i=1;i<=$#;i++)); do if [ "${!i}" = "--url-auth" ]; then j=$((i+1)); v="${!j}"
      if [ "$v" = sprite ] && [ -n "${STUB_SLOW_RESTORE:-}" ]; then touch "$STUB_DIR/restoring"; sleep "$STUB_SLOW_RESTORE"; fi
      if [ "$v" = public ] || [ "${STUB_STUCK_PUBLIC:-0}" != 1 ]; then echo "$v" > "$state"; fi; fi; done;;
  exec)
    if [[ "$*" == *"services list"* ]]; then printf '%b\n' "${STUB_SERVICES:-NAME STATUS\nipprobe running}"; fi;;
esac
exit 0
"""


class TestPublicWindow(unittest.TestCase):
    def _run(self, sprite: str = "srdtest-dryrun", client: str = "true", code: str = "401",
             **env: str) -> tuple[int, str, str]:
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        stub = Path(tmp) / "sprite"
        stub.write_text(STUB_SPRITE)
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        curl = Path(tmp) / "curl"
        curl.write_text(f"#!/usr/bin/env bash\necho -n {code}\n")
        curl.chmod(curl.stat().st_mode | stat.S_IEXEC)
        log = Path(tmp) / "log"
        e = {**os.environ, "SPRITE_BIN": str(stub), "CURL_BIN": str(curl), "PROBE_CLIENT": client,
             "STUB_LOG": str(log), "STUB_DIR": tmp, **env}
        p = subprocess.run(["bash", str(SPRITE_DIR / "public_window.sh"), "o", sprite, "203.0.113.9"],
                           capture_output=True, text=True, env=e, timeout=60)
        return p.returncode, p.stderr, log.read_text() if log.exists() else ""

    def test_happy_path_opens_then_closes_and_verifies(self) -> None:
        rc, err, log = self._run()
        self.assertEqual(rc, 0, err)
        lines = log.splitlines()
        pub = next(i for i, x in enumerate(lines) if "--url-auth public" in x)
        priv = max(i for i, x in enumerate(lines) if "--url-auth sprite" in x)
        self.assertLess(pub, priv)
        self.assertTrue(any("services delete ipprobe" in x for x in lines[pub:]))
        self.assertIn("--max-requests,2", log)

    def test_another_service_means_the_url_is_never_opened(self) -> None:
        rc, err, log = self._run(STUB_SERVICES="NAME STATUS\\nipprobe running\\nsrd-gateway running")
        self.assertEqual(rc, 1)
        self.assertIn("ipprobe must be the only service", err)
        self.assertNotIn("--url-auth public", log)

    def test_teardown_fails_if_auth_doesnt_read_back_sprite(self) -> None:
        rc, err, _ = self._run(STUB_STUCK_PUBLIC="1")
        self.assertEqual(rc, 1)
        self.assertIn("TEARDOWN FAILED", err)

    def test_teardown_fails_if_an_unauthenticated_get_isnt_refused(self) -> None:
        rc, err, _ = self._run(code="200")
        self.assertEqual(rc, 1)
        self.assertIn("TEARDOWN FAILED", err)

    def test_a_failing_client_still_closes_the_window(self) -> None:
        rc, err, log = self._run(client="false")
        self.assertNotEqual(rc, 0)
        self.assertIn("--url-auth sprite", log)
        self.assertIn("url-auth=sprite", err)

    def test_a_second_signal_during_the_restore_cant_leave_the_url_public(self) -> None:
        """#189 r3 MF1: Ctrl-C while the probe runs, then Ctrl-C again (and TERM) while url-auth is being restored."""
        import signal

        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        stub = Path(tmp) / "sprite"
        stub.write_text(STUB_SPRITE)
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        curl = Path(tmp) / "curl"
        curl.write_text("#!/usr/bin/env bash\necho -n 401\n")
        curl.chmod(curl.stat().st_mode | stat.S_IEXEC)
        env = {**os.environ, "SPRITE_BIN": str(stub), "CURL_BIN": str(curl), "PROBE_CLIENT": "sleep 30",
               "STUB_LOG": str(Path(tmp) / "log"), "STUB_DIR": tmp, "STUB_SLOW_RESTORE": "2"}
        p = subprocess.Popen(["bash", str(SPRITE_DIR / "public_window.sh"), "o", "srdtest-dryrun", "203.0.113.9"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                             start_new_session=True)
        auth = Path(tmp) / "auth"

        def wait_for(cond, secs: float) -> None:
            end = time.monotonic() + secs
            while time.monotonic() < end and not cond():
                time.sleep(0.05)

        wait_for(lambda: auth.exists() and auth.read_text().strip() == "public", 20)
        self.assertEqual(auth.read_text().strip(), "public", "window opened")
        os.killpg(p.pid, signal.SIGINT)  # first Ctrl-C (to the whole foreground group, like a terminal)
        wait_for(lambda: (Path(tmp) / "restoring").exists(), 10)
        self.assertTrue((Path(tmp) / "restoring").exists(), "restore started")
        os.killpg(p.pid, signal.SIGINT)  # second Ctrl-C mid-restore
        os.killpg(p.pid, signal.SIGTERM)
        out, err = p.communicate(timeout=30)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(auth.read_text().strip(), "sprite", "the restore finished despite the signals")
        self.assertIn("url-auth=sprite", err)
        self.assertNotIn("TEARDOWN FAILED", err)

    def test_refuses_any_sprite_but_a_throwaway(self) -> None:
        rc, err, log = self._run(sprite="srd-playtest-live")
        self.assertEqual(rc, 2)
        self.assertEqual(log, "", "no sprite call at all")


if __name__ == "__main__":
    unittest.main()
