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
               "allowed_endpoints": ["/v1beta/openai/chat/completions"]}
SPRITE_ARGS = ["sprite", "--sprite", "srd-playtest-live", "--org", "admin-mischief-dev", "--connection", "conn_abc123",
               "--gateway-url", "https://api.sprites.dev/v1/gateway/custom_api/conn_abc123/v1beta/openai/chat/completions"]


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
               "SRD_DRILL_MAX_WAIT": "2"}
        return env, log

    def _state(self, env: dict[str, str]) -> dict:
        return json.loads(Path(env["FAKE_STATE"]).read_text())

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
            self.assertIn("sprite config update -o admin-mischief-dev -s srd-playtest-live --url-auth sprite", out)
            self.assertIn("--data @" + str(REPO_ROOT / "docs" / "hosting" / "connector-policy-kill.json"), out)
            self.assertIn("--data @" + str(REPO_ROOT / "docs" / "hosting" / "connector-policy-live.json"), out)
            self.assertIn("https://api.sprites.dev/v1/oauth/connections/conn_abc123 ", out)
            self.assertNotIn('{"access_policy": {}}', out, "the kill is the reviewed deny policy, never {}")
            self.assertIn("never deleted", out)
            self.assertIn("sprite destroy -o admin-mischief-dev srd-playtest-live", out)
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
            for name in ("kill on: /healthz 503 inside the Sprite", "kill on: srd-web children gone", "kill on: audit records it",
                         "url-auth sprite: an anonymous request gets 401 or 403",
                         "connector: full PUT of the kill policy, read back and diffed",
                         "connector: the model gateway answers 403 from inside the Sprite",
                         "restore: full PUT of the live policy, read back and diffed",
                         "restore: the model gateway gives a real non-403 answer",
                         "restore: kill off, /healthz 200 within 2 s", "restore: kill file gone"):
                self.assertIn(f"PASS {name}", out)
            self.assertEqual(out.count("POLICY MATCHES"), 2)
            st = self._state(env)
            self.assertEqual(st["policy"], LIVE_POLICY, "the connector ends on the reviewed live policy")
            self.assertFalse(st["killed"], "the app kill is undone")
            calls = log.read_text()
            self.assertNotIn(TOKEN, calls, "the token never reaches curl's argv")
            self.assertIn("--config", calls)
            self.assertNotIn("destroy", calls)
            self.assertEqual([p for p in os.listdir(tmp) if p.startswith("srd-drill-auth")], [], "the auth file is removed")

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

    def test_missing_or_wrong_answers_never_count_as_a_pass(self) -> None:
        cases = {
            "children exec fails": ({"FAKE_CHILDREN": ""}, "FAIL kill on: srd-web children gone"),
            "children still alive": ({"FAKE_CHILDREN": "alive"}, "FAIL kill on: srd-web children gone"),
            "anonymous 500": ({"FAKE_ANON": "500"}, "FAIL url-auth sprite: an anonymous request gets 401 or 403"),
            "anonymous 200": ({"FAKE_ANON": "200"}, "FAIL url-auth sprite: an anonymous request gets 401 or 403"),
            "restore probe 500": ({"FAKE_MODEL": "500"}, "FAIL restore: the model gateway gives a real non-403 answer"),
        }
        for label, (knobs, want) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                env, _ = self._fake_bin(tmp)
                proc = self._live({**env, **knobs})
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn(want, proc.stdout)
                st = self._state(env)
                self.assertFalse(st["killed"], "the trap still undoes the app kill")
                self.assertIn(st["policy"], (None, LIVE_POLICY), "the connector is never left on the kill policy")

    def test_live_needs_explicit_confirmation_and_args_are_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, log = self._fake_bin(tmp)
            proc = self._run([*SPRITE_ARGS, "--live"], env=env)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("Refusing", proc.stderr)
            proc = self._run(SPRITE_ARGS + ["--live", "--i-understand-this-takes-the-playtest-down"],
                             env={k: v for k, v in env.items() if k != "SPRITES_TOKEN"})
            self.assertEqual(proc.returncode, 2)
            gw = SPRITE_ARGS[SPRITE_ARGS.index("--gateway-url") + 1]
            bad = [
                ["sprite", "--sprite", "some-other-sprite", *SPRITE_ARGS[3:]],
                [*SPRITE_ARGS[:3], "--org", "another-org", *SPRITE_ARGS[5:]],
                [*SPRITE_ARGS[:7], "--gateway-url", "https://evil.example/v1"],
                [*SPRITE_ARGS[:7], "--gateway-url", gw.replace("conn_abc123", "conn_other")],
                [*SPRITE_ARGS[:5], "--connection", "conn;rm -rf /", *SPRITE_ARGS[7:]],
                [*SPRITE_ARGS, "--put-path", "weird"],
                [*SPRITE_ARGS, "--data-dir", "relative/path"],
                [*SPRITE_ARGS, "--kill-policy", "/tmp/x.json"],
                ["nonsense"],
            ]
            for args in bad:
                with self.subTest(args=args):
                    self.assertEqual(self._run(args, env=env).returncode, 2)
            self.assertFalse(log.exists())

    def test_gateway_url_must_name_this_connection_anchored(self) -> None:
        gw = "https://api.sprites.dev/v1/gateway/"
        ok = [("conn_abc123", gw + "google/conn_abc123/v1beta/openai/chat/completions"),
              ("conn_abc123", gw + "custom_api/conn_abc123/v1beta/openai/chat/completions"),
              ("conn_abc123", gw + "conn_abc123/v1beta/openai/chat/completions")]
        bad = [("gateway", gw + "google/conn_abc123/v1beta/openai/chat/completions"),
               ("v1", gw + "google/conn_abc123/v1beta/openai/chat/completions"),
               ("custom_api", gw + "custom_api/conn_abc123/v1beta/openai/chat/completions"),
               ("google", gw + "google/conn_abc123/v1"),
               ("conn_abc", gw + "google/conn_abc123/v1"),
               ("conn_abc123", gw + "a/b/conn_abc123/v1"),
               ("conn_abc123", gw + "google/conn_other/conn_abc123/v1"),
               ("conn_abc123", "https://evil.example/v1/gateway/google/conn_abc123/v1")]
        for conn, url in ok + bad:
            args = ["sprite", "--sprite", "srdtest-dryrun", "--org", "admin-mischief-dev", "--connection", conn, "--gateway-url", url]
            with self.subTest(conn=conn, url=url):
                self.assertEqual(self._run(args).returncode, 0 if (conn, url) in ok else 2)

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


if __name__ == "__main__":
    unittest.main()
