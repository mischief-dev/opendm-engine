"""#188 (hosting H5): scripts/gateway_drill.sh, the kill-switch drill.

- Local mode runs layer 1 end to end against a real gateway and srd-web child on 127.0.0.1: `kill on` turns every
  route to 503 and stops the children; `kill off` resumes without a restart (#192); a kill file survives a restart.
- Sprite mode is a dry run by default and must make no calls at all. A fake `sprite` and `curl` on PATH record any
  call. --live is refused without the explicit confirmation flag.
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
        log = Path(tmp) / "calls.log"
        bindir = Path(tmp) / "bin"
        bindir.mkdir()
        for tool in ("sprite", "curl"):
            p = bindir / tool
            p.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{log}"\nexit 0\n', encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IXUSR)
        return {"PATH": f"{bindir}:{os.environ.get('PATH', '')}", "SPRITES_TOKEN": "tok-should-never-print"}, log

    def test_sprite_mode_is_a_dry_run_by_default_and_makes_no_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, log = self._fake_bin(tmp)
            proc = self._run(SPRITE_ARGS, env={**env, "TMPDIR": tmp})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertFalse(log.exists(), f"dry run called: {log.read_text() if log.exists() else ''}")
            out = proc.stdout
            self.assertIn("DRY RUN COMPLETE (no calls made)", out)
            self.assertIn("srdgw kill on", out)
            self.assertIn("sprite config update -o admin-mischief-dev -s srd-playtest-live --url-auth sprite", out)
            self.assertIn("--data @" + str(REPO_ROOT / "docs" / "hosting" / "connector-policy-kill.json"), out)
            self.assertIn("--data @" + str(REPO_ROOT / "docs" / "hosting" / "connector-policy-live.json"), out)
            self.assertIn("https://api.sprites.dev/v1/oauth/connections/conn_abc123 ", out)
            self.assertNotIn('{"access_policy": {}}', out, "the kill is the reviewed deny policy, never {}")
            self.assertIn("never deleted", out)
            self.assertIn("sprite destroy -o admin-mischief-dev srd-playtest-live", out)
            self.assertIn("NOT a kill", out)
            self.assertNotIn("tok-should-never-print", out + proc.stderr)

    def test_live_needs_explicit_confirmation_and_args_are_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, log = self._fake_bin(tmp)
            proc = self._run([*SPRITE_ARGS, "--live"], env=env)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("Refusing", proc.stderr)
            self.assertFalse(log.exists())
            bad = [
                ["sprite", "--sprite", "Bad Name", *SPRITE_ARGS[3:]],
                [*SPRITE_ARGS[:7], "--gateway-url", "https://evil.example/v1"],
                [*SPRITE_ARGS[:5], "--connection", "conn;rm -rf /", *SPRITE_ARGS[7:]],
                [*SPRITE_ARGS, "--put-path", "weird"],
                [*SPRITE_ARGS, "--data-dir", "relative/path"],
                ["nonsense"],
            ]
            for args in bad:
                with self.subTest(args=args):
                    self.assertEqual(self._run(args, env=env).returncode, 2)
            self.assertFalse(log.exists())

    def test_live_refuses_a_kill_policy_that_is_not_a_full_deny(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, log = self._fake_bin(tmp)
            live = Path(tmp) / "live.json"
            live.write_text('{"access_policy": {"allow_all": false, "name_prefix": "srd-playtest-live", '
                            '"sprite_labels": ["srd-key=gemini-live"]}}', encoding="utf-8")
            weak_kills = {
                "empty": {},
                "allow all": {"allow_all": True, "name_prefix": "srd-killed-nomatch"},
                "overlapping prefix": {"allow_all": False, "name_prefix": "srd-playtest"},
                "live label": {"allow_all": False, "name_prefix": "srd-killed-nomatch", "sprite_labels": ["srd-key=gemini-live"]},
            }
            for label, policy in weak_kills.items():
                weak = Path(tmp) / "weak.json"
                weak.write_text(json.dumps({"access_policy": policy}), encoding="utf-8")
                with self.subTest(label):
                    proc = self._run([*SPRITE_ARGS, "--kill-policy", str(weak), "--live-policy", str(live), "--live",
                                      "--i-understand-this-takes-the-playtest-down"], env=env)
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertIn("can't match the live Sprite", proc.stderr)
            self.assertFalse(log.exists(), "refused before any call")


if __name__ == "__main__":
    unittest.main()
