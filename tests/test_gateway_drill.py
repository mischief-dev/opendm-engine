"""#188 (hosting H5): scripts/gateway_drill.sh, the kill-switch drill.

- Local mode runs layer 1 end to end against a real gateway and srd-web child on 127.0.0.1: `kill on` turns every
  route to 503 and stops the children; `kill off` resumes without a restart (#192); a kill file survives a restart.
- Sprite mode is a dry run by default and must make no calls at all. A fake `sprite` and `curl` on PATH
  (tests/fixtures/fake_sprite_curl.py) record any call.
- Live mode, against the fakes: every layer is killed and then restored by an EXIT trap, even after a failure
  right after the kill PUT. A missing or wrong answer never counts as a pass. The token never reaches argv. Bad
  args and anything but the reviewed kill policy are refused before any call.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import REPO_ROOT

DRILL = REPO_ROOT / "scripts" / "gateway_drill.sh"
TOKEN = "tok-should-never-print-0123456789"
KILL_POLICY = {"allow_all": False, "name_prefix": "srd-killed-nomatch", "sprite_labels": ["srd-killed=nomatch"],
               "blocked_endpoints": ["/*"]}
LIVE_POLICY = {"allow_all": False, "name_prefix": "srd-playtest-live", "sprite_labels": ["srd-key=gemini-live"],
               "allowed_endpoints": ["/v1beta/models/gemini-4-neon:generateContent",
                                     "/v1beta/models/gemini-4-neon:streamGenerateContent"],
               "blocked_endpoints": ["/v1beta/files*", "/upload/*", "/v1beta/cachedContents*", "/v1beta/tunedModels*",
                                     "/v1beta/batches*", "/v1beta/models", "/v1beta/openai/*"]}
BLOCKWINS_POLICY = {**LIVE_POLICY, "allowed_endpoints": [*LIVE_POLICY["allowed_endpoints"], "/v1beta/models"],
                    "blocked_endpoints": [*LIVE_POLICY["blocked_endpoints"], "/v1beta/models/gemini-4-neon:generateContent"]}
CONN = "DeaSns9CUT6lucCL8NRz1w"
GW = f"https://api.sprites.dev/v1/gateway/gemini/{CONN}"
SPRITE_ARGS = ["sprite", "--sprite", "srd-playtest-live-01", "--org", "opendm-demo", "--connection", CONN,
               "--other-sprite", "srdtest-dryrun"]


@unittest.skipUnless(shutil.which("bash") and shutil.which("curl"), "needs bash and curl")
class TestGatewayDrill(unittest.TestCase):
    def _run(self, args: list[str], env: dict[str, str] | None = None, timeout: int = 180) -> subprocess.CompletedProcess[str]:
        e = {**os.environ, "PYTHON": sys.executable, **(env or {})}
        return subprocess.run(["bash", str(DRILL), *args], capture_output=True, text=True, timeout=timeout, env=e)

    def test_local_drill_passes_layer_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run(["local"], env={"TMPDIR": tmp})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            out = proc.stdout
            self.assertIn("DRILL PASSED", out)
            self.assertNotIn("FAIL ", out)
            for name in ("kill on: /healthz 503", "kill on: tester route 503", "kill on: children stopped",
                         "kill on: audit records it", "kill off: running gateway resumes within 2 s, no restart",
                         "kill file survives a restart"):
                self.assertIn(f"PASS {name}", out)
            self.assertEqual(os.listdir(tmp), [], "the drill cleans up its throwaway gateway")
        leftover = subprocess.run(["pgrep", "-f", tmp], capture_output=True, text=True)
        self.assertEqual(leftover.stdout.strip(), "", "no gateway or srd-web process is left running")

    def _fake_bin(self, tmp: str) -> tuple[dict[str, str], Path]:
        """Put the fake sprite and curl (tests/fixtures/fake_sprite_curl.py) on PATH. Returns (env, call log)."""
        log = Path(tmp) / "calls.log"
        bindir = Path(tmp) / "bin"
        bindir.mkdir()
        src = (REPO_ROOT / "tests" / "fixtures" / "fake_sprite_curl.py").read_text(encoding="utf-8")
        for tool in ("sprite", "curl"):
            p = bindir / tool
            p.write_text(src.replace("#!/usr/bin/env python3", f"#!{sys.executable}", 1), encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IXUSR)
        env = {"PATH": f"{bindir}:{os.environ.get('PATH', '')}", "SPRITES_TOKEN": TOKEN,
               "FAKE_STATE": str(Path(tmp) / "state.json"), "FAKE_LOG": str(log), "TMPDIR": tmp,
               "SRD_DRILL_MAX_WAIT": "2",
               "FAKE_INITIAL_POLICY": str(REPO_ROOT / "docs" / "hosting" / "connector-policy-live.json")}
        return env, log

    def _state(self, env: dict[str, str]) -> dict:
        path = Path(env["FAKE_STATE"])
        if not path.exists():  # nothing was changed: the fake's initial state (the live policy, not killed)
            return {"policy": LIVE_POLICY, "killed": False, "ever_killed": False}
        return json.loads(path.read_text())

    def _live(self, env: dict[str, str], *extra: str) -> subprocess.CompletedProcess[str]:
        return self._run([*SPRITE_ARGS, "--live", "--i-understand-this-takes-the-playtest-down", *extra], env=env, timeout=240)

    def test_sprite_mode_is_a_dry_run_by_default_and_makes_no_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, log = self._fake_bin(tmp)
            proc = self._run(SPRITE_ARGS, env=env)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertFalse(log.exists(), f"dry run called: {log.read_text() if log.exists() else ''}")
            out = proc.stdout
            self.assertIn("DRY RUN COMPLETE (no calls made)", out)
            self.assertIn("srdgw kill on", out)
            self.assertIn("srdgw kill off", out)
            self.assertIn("sprite config update -o opendm-demo -s srd-playtest-live-01 --url-auth sprite", out)
            self.assertIn("--data @" + str(REPO_ROOT / "docs" / "hosting" / "connector-policy-kill.json"), out)
            self.assertIn("--data @" + str(REPO_ROOT / "docs" / "hosting" / "connector-policy-live.json"), out)
            self.assertIn(f"https://api.sprites.dev/v1/oauth/connections/{CONN} ", out)
            self.assertIn(f"{GW}/v1beta/models/gemini-4-neon:generateContent", out)
            self.assertIn("connector-policy-blockwins.json", out)
            self.assertIn("-s srdtest-dryrun", out, "the prefix-denial check runs from the other Sprite")
            self.assertNotIn('{"access_policy": {}}', out, "the kill is the reviewed deny policy, never {}")
            self.assertIn("never deleted", out)
            self.assertIn("sprite destroy -o opendm-demo srd-playtest-live-01", out)
            self.assertIn("NOT a kill", out)
            self.assertNotIn(TOKEN, out + proc.stderr)

    def test_live_run_kills_every_layer_then_restores_and_verifies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, log = self._fake_bin(tmp)
            proc = self._live(env)
            out = proc.stdout
            self.assertEqual(proc.returncode, 0, out + proc.stderr)
            self.assertIn("DRILL PASSED", out)
            self.assertNotIn("FAIL ", out)
            for name in ("policy: generateContent passes the connector", "policy: streamGenerateContent passes the connector",
                         "policy: blocked: GET /v1beta/models", "policy: blocked: GET /v1beta/files",
                         "policy: blocked: POST /v1beta/openai/chat/completions",
                         "policy: a Sprite outside the prefix (srdtest-dryrun) is denied",
                         "policy: block-wins: generateContent (on both lists) is refused",
                         "policy: exact-path block: GET /v1beta/models (on both lists) is refused",
                         "policy: block-wins: generateContent passes again",
                         "kill on: /healthz 503 inside the Sprite", "kill on: srd-web children gone", "kill on: audit records it",
                         "url-auth sprite: an anonymous request gets 401 or 403 (JSON) and a 302 to the sprites.dev login (plain)",
                         "connector: full PUT of the kill policy, read back and diffed",
                         "connector: the model gateway answers 403 from inside the Sprite",
                         "restore: full PUT of the live policy, read back and diffed",
                         "restore: the model gateway gives a real non-403 answer",
                         "restore: kill off, /healthz 200 within 2 s", "restore: kill file gone"):
                self.assertIn(f"PASS {name}", out)
            self.assertEqual(out.count("POLICY MATCHES"), 4, "block-wins PUT, back to live, kill PUT, restore")
            # #211: both anonymous paths were asked: plain (302 to sprites.dev) and JSON (401).
            anon = [line for line in log.read_text().splitlines() if ".sprites.app" in line]
            self.assertTrue(any("Accept: application/json" in line for line in anon), anon)
            self.assertTrue(any("Accept:" not in line and "%{redirect_url}" in line for line in anon), anon)
            st = self._state(env)
            self.assertEqual(st["policy"], LIVE_POLICY, "the connector ends on the reviewed live policy")
            self.assertFalse(st["killed"], "the app kill is undone")
            calls = log.read_text()
            self.assertNotIn(TOKEN, calls, "the token never reaches curl's argv")
            self.assertIn("--config", calls)
            self.assertNotIn("destroy", calls)
            self.assertEqual([p for p in os.listdir(tmp) if p.startswith("srd-drill-auth")], [], "the auth file is removed")

    def test_read_back_allow_all_omitted_matches_but_true_or_string_false_mismatches(self) -> None:
        """#209: the real API omits allow_all when it's false. Absent counts as false; a present non-false value
        still mismatches."""
        with tempfile.TemporaryDirectory() as tmp:
            env, _ = self._fake_bin(tmp)
            proc = self._live(env)  # the fake omits allow_all by default
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(proc.stdout.count("POLICY MATCHES"), 4)
            # The fake's GET really omits it, as the real API does.
            cfg = Path(tmp) / "auth.cfg"
            cfg.write_text(f'header = "Authorization: Bearer {TOKEN}"\n')
            cfg.chmod(0o600)
            got = subprocess.run([str(Path(tmp) / "bin" / "curl"), "--config", str(cfg),
                                  f"https://api.sprites.dev/v1/oauth/connections/{CONN}"],
                                 capture_output=True, text=True, env={**os.environ, **env}, timeout=30)
            policy = json.loads(got.stdout)["connection"]["access_policy"]
            self.assertEqual(policy["name_prefix"], "srd-playtest-live")
            self.assertNotIn("allow_all", policy)
        for knob, shown in (("true", "True"), ("string-false", "'false'")):
            with self.subTest(readback=knob), tempfile.TemporaryDirectory() as tmp:
                env, _ = self._fake_bin(tmp)
                proc = self._live({**env, "FAKE_READBACK_ALLOW_ALL": knob})
                out = proc.stdout
                self.assertEqual(proc.returncode, 1, out)
                self.assertIn(f"POLICY MISMATCH: differs={{'allow_all': (False, {shown})}}", out)
                self.assertNotIn("POLICY MATCHES", out)
                self.assertIn("DRILL FAILED", out)

    def test_a_failure_right_after_the_kill_put_still_restores(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, _ = self._fake_bin(tmp)
            proc = self._live({**env, "FAKE_FAIL_GET_AFTER_KILL": "1"})
            out = proc.stdout
            self.assertEqual(proc.returncode, 1, out)
            self.assertIn("FAIL connector: full PUT of the kill policy, read back and diffed", out)
            self.assertIn("PASS restore: full PUT of the live policy, read back and diffed", out)
            self.assertIn("PASS restore: kill off, /healthz 200 within 2 s", out)
            self.assertIn("DRILL FAILED", out)
            st = self._state(env)
            self.assertEqual(st["policy"], LIVE_POLICY)
            self.assertFalse(st["killed"])
            self.assertEqual([p for p in os.listdir(tmp) if p.startswith("srd-drill-auth")], [])

    def test_an_interrupt_right_after_the_kill_put_still_restores(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, _ = self._fake_bin(tmp)
            proc = self._live({**env, "FAKE_TERM_AFTER_KILL_PUT": "1"})
            out = proc.stdout
            self.assertEqual(proc.returncode, 143, out)
            self.assertIn("DRILL INTERRUPTED", out)
            self.assertIn("PASS restore: full PUT of the live policy, read back and diffed", out)
            self.assertIn("PASS restore: kill off, /healthz 200 within 2 s", out)
            st = self._state(env)
            self.assertEqual(st["policy"], LIVE_POLICY)
            self.assertFalse(st["killed"])
            self.assertEqual([p for p in os.listdir(tmp) if p.startswith("srd-drill-auth")], [])

    def test_an_exact_models_block_that_does_not_hold_fails_the_drill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, _ = self._fake_bin(tmp)
            proc = self._live({**env, "FAKE_EXACT_BLOCK_BROKEN": "1"})
            self.assertEqual(proc.returncode, 1, proc.stdout)
            self.assertIn("FAIL policy: exact-path block: GET /v1beta/models (on both lists) is refused", proc.stdout)
            self.assertNotIn("kill on:", proc.stdout, "nothing is killed when the live policy doesn't verify")
            self.assertEqual(self._state(env)["policy"], LIVE_POLICY, "the trap restored the live policy")

    def test_missing_or_wrong_answers_never_count_as_a_pass(self) -> None:
        ANON_FAIL = "FAIL url-auth sprite: an anonymous request gets 401 or 403 (JSON) and a 302 to the sprites.dev login (plain)"
        cases = {
            "children exec fails": ({"FAKE_CHILDREN": ""}, "FAIL kill on: srd-web children gone"),
            "children still alive": ({"FAKE_CHILDREN": "alive"}, "FAIL kill on: srd-web children gone"),
            "anonymous JSON 500": ({"FAKE_ANON": "500"}, ANON_FAIL),
            "anonymous JSON 200": ({"FAKE_ANON": "200"}, ANON_FAIL),
            # #211: the JSON path must be 401/403; a redirect there isn't a refusal.
            "anonymous JSON 302": ({"FAKE_ANON": "302"}, ANON_FAIL),
            # #211: the plain path must be a 302 to exactly the sprites.dev auth host, with no app content.
            "plain 200": ({"FAKE_ANON_PLAIN": "200"}, ANON_FAIL),
            "plain 401, no redirect": ({"FAKE_ANON_PLAIN": "401"}, ANON_FAIL),
            "plain 301 to sprites.dev": ({"FAKE_ANON_PLAIN": "301"}, ANON_FAIL),
            "plain 302 to the app host": ({"FAKE_ANON_LOCATION": "https://srd-playtest-live-abc123.sprites.app/auth/sprite"}, ANON_FAIL),
            "plain 302, relative": ({"FAKE_ANON_LOCATION": "/auth/sprite"}, ANON_FAIL),
            "plain 302 to an attacker host": ({"FAKE_ANON_LOCATION": "https://sprites.dev.evil.example/auth/sprite"}, ANON_FAIL),
            "plain 302 to a lookalike": ({"FAKE_ANON_LOCATION": "https://evil.example/auth/sprite?u=https://sprites.dev/auth/sprite"}, ANON_FAIL),
            "plain 302 with userinfo": ({"FAKE_ANON_LOCATION": "https://sprites.dev@evil.example/auth/sprite"}, ANON_FAIL),
            "plain 302 to sprites.dev outside /auth/": ({"FAKE_ANON_LOCATION": "https://sprites.dev/login"}, ANON_FAIL),
            "plain 302 over http": ({"FAKE_ANON_LOCATION": "http://sprites.dev/auth/sprite"}, ANON_FAIL),
            "plain 302 with app content": ({"FAKE_ANON_BODY": '{"ok": true}'}, ANON_FAIL),
            "provider 500": ({"FAKE_MODEL": "500"}, "FAIL policy: generateContent passes the connector"),
        }
        for label, (knobs, want) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                env, _ = self._fake_bin(tmp)
                proc = self._live({**env, **knobs})
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn(want, proc.stdout)
                st = self._state(env)
                self.assertFalse(st["killed"], "the trap still undoes the app kill")
                self.assertEqual(st["policy"], LIVE_POLICY, "the connector is never left on the kill policy")

    def test_live_needs_explicit_confirmation_and_args_are_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, log = self._fake_bin(tmp)
            proc = self._run([*SPRITE_ARGS, "--live"], env=env)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("Refusing", proc.stderr)
            proc = self._run([*SPRITE_ARGS[:7], "--live", "--i-understand-this-takes-the-playtest-down"], env=env)
            self.assertEqual(proc.returncode, 2, "live needs --other-sprite for the prefix denial")
            self.assertIn("--other-sprite", proc.stderr)
            proc = self._run(SPRITE_ARGS + ["--live", "--i-understand-this-takes-the-playtest-down"],
                             env={k: v for k, v in env.items() if k != "SPRITES_TOKEN"})
            self.assertEqual(proc.returncode, 2)
            bad = [
                ["sprite", "--sprite", "some-other-sprite", *SPRITE_ARGS[3:]],
                [*SPRITE_ARGS[:3], "--org", "another-org", *SPRITE_ARGS[5:]],
                [*SPRITE_ARGS, "--gateway-url", "https://evil.example/v1"],
                [*SPRITE_ARGS, "--put-path", "custom_api"],
                [*SPRITE_ARGS[:5], "--connection", "conn;rm -rf /", *SPRITE_ARGS[7:]],
                [*SPRITE_ARGS[:7], "--other-sprite", "srd-playtest-live-2"],
                [*SPRITE_ARGS[:7], "--other-sprite", "random-sprite"],
                [*SPRITE_ARGS, "--model", "Gemini/../x"],
                [*SPRITE_ARGS, "--data-dir", "relative/path"],
                [*SPRITE_ARGS, "--kill-policy", "/tmp/x.json"],
                ["nonsense"],
            ]
            for args in bad:
                with self.subTest(args=args):
                    self.assertEqual(self._run(args, env=env).returncode, 2)
            self.assertFalse(log.exists())

    def test_only_the_exact_org_and_sprite_pairs_are_accepted(self) -> None:
        """CoS 5831/5834: only the pool (opendm-demo, srd-playtest-live-01..03), as exact org/sprite
        pairs; the legacy pairs and anything near are refused (a dry run either way: nothing is called)."""
        good = [("opendm-demo", "srd-playtest-live-01"), ("opendm-demo", "srd-playtest-live-02"),
                ("opendm-demo", "srd-playtest-live-03")]
        bad = [("admin-mischief-dev", "srd-playtest-live"),  # CoS 5834: the legacy pairs, refused (fail closed)
               ("admin-mischief-dev", "srdtest-dryrun"),
               ("opendm-demo", "srdtest-dryrun"),
               ("admin-mischief-dev", "srd-playtest-live-01"),  # a pool Sprite in the wrong org
               ("opendm-demo", "srd-playtest-live"),  # the old name in the pool's org
               ("another-org", "srd-playtest-live-02"),
               ("opendm-demo", "srd-playtest-live-04"),  # not in the pool
               ("opendm-demo", "srd-playtest-live-0"),  # a prefix only
               ("opendm-demo", "srd-playtest-live-"),
               ("opendm-demo", "srd-playtest-live-01x"),
               ("opendm-demo", "srd-playtest-live-01/x"),
               ("opendm-demo-x", "srd-playtest-live-01"),
               ("opendm", "srd-playtest-live-01"),
               ("", "srd-playtest-live-01"), ("opendm-demo", "")]
        for org, name in good + bad:
            with self.subTest(org=org, sprite=name):
                proc = self._run(["sprite", "--sprite", name, "--org", org, "--connection", CONN])
                self.assertEqual(proc.returncode, 0 if (org, name) in good else 2, proc.stdout + proc.stderr)
                if (org, name) in good:
                    self.assertIn(f"-o {org} -s {name} --url-auth sprite", proc.stdout)

    def test_connection_id_forms_and_the_derived_gateway_url(self) -> None:
        good = [CONN, "conn_abc123", "A" * 16, "x" * 80]
        bad = ["gemini", "v1", "short-id", "conn_", "has space", "a/b", "x" * 81, "conn;rm"]
        for conn in good + bad:
            args = ["sprite", "--sprite", "srd-playtest-live-01", "--org", "opendm-demo", "--connection", conn]
            with self.subTest(conn=conn):
                proc = self._run(args)
                self.assertEqual(proc.returncode, 0 if conn in good else 2, proc.stdout + proc.stderr)
                if conn in good:
                    self.assertIn(f"https://api.sprites.dev/v1/gateway/gemini/{conn}/v1beta/models/", proc.stdout)

    def test_the_real_children_probe(self) -> None:
        """The exact probe the drill runs inside the Sprite (CHILDREN_PROBE), run for real here."""
        import re

        m = re.search(r"^CHILDREN_PROBE='(.*)'$", DRILL.read_text(encoding="utf-8"), re.MULTILINE)
        assert m is not None
        probe = m.group(1)
        self.assertIsNone(re.search(r"[s]rd-web --gateway", probe), "the probe's own command line must not match it")
        if not shutil.which("pgrep"):
            self.skipTest("pgrep not installed")
        decoy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "srd-web --gateway"])
        try:
            out = subprocess.run(["/bin/sh", "-c", probe], capture_output=True, text=True, timeout=30).stdout.strip()
            self.assertEqual(out, "alive", "a running srd-web --gateway child is seen")
        finally:
            decoy.kill()
            decoy.wait()
        with tempfile.TemporaryDirectory() as empty:
            out = subprocess.run(["/bin/sh", "-c", probe], capture_output=True, text=True, timeout=30,
                                 env={"PATH": empty}).stdout.strip()
        self.assertEqual(out, "error: pgrep not found", "a missing pgrep is an error, never 'gone'")

    def test_kill_policy_must_be_exactly_the_reviewed_file(self) -> None:
        """A copy of the script in a scratch repo, with a weakened kill file: refused before any call."""
        weak_kills = {
            "empty": {},
            "allow all": {**KILL_POLICY, "allow_all": True},
            "no endpoint block": {k: v for k, v in KILL_POLICY.items() if k != "blocked_endpoints"},
            "overlapping prefix": {**KILL_POLICY, "name_prefix": "srd-playtest"},
            "live label": {**KILL_POLICY, "sprite_labels": ["srd-key=gemini-live"]},
        }
        for label, policy in [*weak_kills.items(), ("missing", None)]:
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                env, log = self._fake_bin(tmp)
                repo = Path(tmp) / "repo"
                (repo / "scripts").mkdir(parents=True)
                (repo / "docs" / "hosting").mkdir(parents=True)
                shutil.copy(DRILL, repo / "scripts" / "gateway_drill.sh")
                shutil.copy(REPO_ROOT / "docs" / "hosting" / "connector-policy-live.json", repo / "docs" / "hosting")
                shutil.copy(REPO_ROOT / "docs" / "hosting" / "connector-policy-blockwins.json", repo / "docs" / "hosting")
                if policy is not None:
                    (repo / "docs" / "hosting" / "connector-policy-kill.json").write_text(json.dumps({"access_policy": policy}))
                for live in (False, True):
                    args = SPRITE_ARGS + (["--live", "--i-understand-this-takes-the-playtest-down"] if live else [])
                    proc = subprocess.run(["bash", str(repo / "scripts" / "gateway_drill.sh"), *args], capture_output=True,
                                          text=True, timeout=60, env={**os.environ, "PYTHON": sys.executable, **env})
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertFalse(log.exists(), "refused before any call")

    def test_reviewed_policy_files_have_the_expected_shape(self) -> None:
        kill = json.loads((REPO_ROOT / "docs" / "hosting" / "connector-policy-kill.json").read_text())["access_policy"]
        self.assertEqual(kill, KILL_POLICY)
        live = json.loads((REPO_ROOT / "docs" / "hosting" / "connector-policy-live.json").read_text())["access_policy"]
        self.assertEqual(live, LIVE_POLICY)
        blockwins = json.loads((REPO_ROOT / "docs" / "hosting" / "connector-policy-blockwins.json").read_text())["access_policy"]
        self.assertEqual(blockwins, BLOCKWINS_POLICY)


if __name__ == "__main__":
    unittest.main()
