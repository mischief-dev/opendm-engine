"""Tests for scripts/run_tests.py parallel runner and SRD_AUTO_TRACE_DIR isolation."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from scripts import run_tests
from srd2024.arena.web_server import DEFAULT_AUTO_TRACE_DIR, TabletopConfig, TabletopSession
from srd2024.engine.store import RulesStore

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNNER = REPO_ROOT / "scripts" / "run_tests.py"


def _write_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(content).lstrip(), encoding="utf-8")


class TestParallelTestRunner(unittest.TestCase):
    def _run_cli(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(RUNNER), *args],
            cwd=str(cwd or REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )

    def test_parity_with_serial_unittest_and_skip_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            _write_file(tests_dir / "__init__.py", "")
            _write_file(
                tests_dir / "test_alpha.py",
                """
                import unittest

                class TestAlpha(unittest.TestCase):
                    def test_one(self):
                        self.assertEqual(1 + 1, 2)

                    @unittest.skip("intentional skip")
                    def test_skipped(self):
                        self.fail("should not run")
                """,
            )
            _write_file(
                tests_dir / "test_beta.py",
                """
                import unittest

                @unittest.skip("class skip")
                class TestClassSkipped(unittest.TestCase):
                    def test_class_skip_a(self):
                        self.fail("should not run")

                class TestBeta(unittest.TestCase):
                    def test_two(self):
                        self.assertTrue(True)
                """,
            )
            _write_file(tests_dir / "helpers.py", "HELPER_VALUE = 123\n")

            code, summary = run_tests.run_parallel_suite(
                tests_dir,
                top_level_dir=root,
                workers=2,
                quiet=True,
            )
            self.assertEqual(code, 0, summary)
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["shards"], 2)
            self.assertEqual(summary["collected"], 4)
            self.assertEqual(summary["expected_discovered"], 4)
            self.assertEqual(summary["skipped"], 2)
            self.assertEqual(summary["parity_issues"], [])

            # Cross-check exact testsRun + skipped parity against serial unittest discover.
            serial = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(tests_dir), "-t", str(root), "-q"],
                cwd=str(root),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(serial.returncode, 0, serial.stderr)
            self.assertIn(f"Ran {summary['tests_run']} tests", serial.stderr)
            self.assertIn("skipped=2", serial.stderr)

    def test_failure_exits_nonzero_and_lists_failing_test_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            _write_file(tests_dir / "__init__.py", "")
            _write_file(
                tests_dir / "test_ok.py",
                """
                import unittest

                class TestOk(unittest.TestCase):
                    def test_passes(self):
                        self.assertTrue(True)
                """,
            )
            _write_file(
                tests_dir / "test_bad.py",
                """
                import unittest

                class TestBad(unittest.TestCase):
                    def test_boom_assert(self):
                        self.assertEqual(1, 2)

                    def test_boom_error(self):
                        raise RuntimeError("kaboom")
                """,
            )

            proc = self._run_cli("-s", str(tests_dir), "-t", str(root), "-j", "2")
            self.assertNotEqual(proc.returncode, 0)
            combined = proc.stdout + proc.stderr
            self.assertIn("test_boom_assert", combined)
            self.assertIn("test_boom_error", combined)
            self.assertIn("FAILED", combined)

    def test_zero_test_shard_fails_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            _write_file(tests_dir / "__init__.py", "")
            _write_file(
                tests_dir / "test_good.py",
                """
                import unittest

                class TestGood(unittest.TestCase):
                    def test_ok(self):
                        self.assertTrue(True)
                """,
            )
            _write_file(tests_dir / "test_empty.py", "X = 1\n")

            proc = self._run_cli("-s", str(tests_dir), "-t", str(root), "-j", "2")
            self.assertNotEqual(proc.returncode, 0)
            combined = proc.stdout + proc.stderr
            self.assertIn("ZERO TESTS COLLECTED", combined)
            self.assertIn("test_empty.py", combined)

    def test_shard_crash_and_import_error_fail_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            _write_file(tests_dir / "__init__.py", "")
            _write_file(
                tests_dir / "test_crash.py",
                """
                import os
                import unittest

                class TestCrash(unittest.TestCase):
                    def test_hard_exit(self):
                        os._exit(2)
                """,
            )
            proc = self._run_cli("-s", str(tests_dir), "-t", str(root), "-j", "1")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("SHARD CRASHED", proc.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            _write_file(tests_dir / "__init__.py", "")
            _write_file(tests_dir / "test_broken_import.py", "import definitely_nonexistent_module_xyz\n")
            proc = self._run_cli("-s", str(tests_dir), "-t", str(root), "-j", "1")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("IMPORT ERROR", proc.stderr)

    def test_per_shard_env_isolation_and_no_repo_tree_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            report_dir = root / "observed"
            report_dir.mkdir()
            _write_file(tests_dir / "__init__.py", "")
            for name in ("test_iso_a.py", "test_iso_b.py"):
                _write_file(
                    tests_dir / name,
                    f"""
                    import json
                    import os
                    import tempfile
                    import unittest
                    from pathlib import Path

                    class TestIso(unittest.TestCase):
                        def test_env_isolated(self):
                            self.assertEqual(os.environ.get("PYTHONDONTWRITEBYTECODE"), "1")
                            td = Path(tempfile.gettempdir()).resolve()
                            home = Path(os.environ["HOME"]).resolve()
                            traces = Path(os.environ["SRD_AUTO_TRACE_DIR"]).resolve()
                            self.assertTrue(td.is_dir())
                            self.assertTrue(home.is_dir())
                            self.assertTrue(traces.is_dir())
                            Path({str(report_dir / (name + ".json"))!r}).write_text(
                                json.dumps({{
                                    "tmpdir": str(td),
                                    "home": str(home),
                                    "traces": str(traces),
                                }}),
                                encoding="utf-8",
                            )
                    """,
                )

            proc = self._run_cli("-s", str(tests_dir), "-t", str(root), "-j", "2")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            a = json.loads((report_dir / "test_iso_a.py.json").read_text(encoding="utf-8"))
            b = json.loads((report_dir / "test_iso_b.py.json").read_text(encoding="utf-8"))
            self.assertNotEqual(a["tmpdir"], b["tmpdir"])
            self.assertNotEqual(a["home"], b["home"])
            self.assertNotEqual(a["traces"], b["traces"])
            # No __pycache__ written into the synthetic test tree.
            self.assertFalse((tests_dir / "__pycache__").exists())

    def test_order_files_for_scheduling_prioritizes_heavy_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            small = d / "test_small.py"
            big = d / "test_big.py"
            known_slow = d / "test_stage4_dst_fuzz.py"
            small.write_text("a" * 10, encoding="utf-8")
            big.write_text("b" * 5000, encoding="utf-8")
            known_slow.write_text("c" * 5, encoding="utf-8")
            ordered = run_tests.order_files_for_scheduling([small, big, known_slow])
            self.assertEqual(ordered, [known_slow, big, small])

    def test_web_server_honors_srd_auto_trace_dir_env(self) -> None:
        rules = RulesStore()
        transcript = {"dungeon": {"id": "ashfall-keep"}, "config": {"seed": 42}}
        with tempfile.TemporaryDirectory() as tmp:
            env_dir = Path(tmp) / "env-traces"
            explicit_dir = Path(tmp) / "explicit-traces"
            with mock.patch.dict(os.environ, {"SRD_AUTO_TRACE_DIR": str(env_dir)}):
                sess_env = TabletopSession(TabletopConfig(dungeon="ashfall-keep"), rules=rules)
                self.assertEqual(sess_env._next_auto_trace_path(transcript).parent, env_dir)

                sess_explicit = TabletopSession(
                    TabletopConfig(dungeon="ashfall-keep", auto_trace_dir=explicit_dir),
                    rules=rules,
                )
                self.assertEqual(sess_explicit._next_auto_trace_path(transcript).parent, explicit_dir)

            with mock.patch.dict(os.environ, {"SRD_AUTO_TRACE_DIR": ""}):
                sess_default = TabletopSession(TabletopConfig(dungeon="ashfall-keep"), rules=rules)
                self.assertEqual(sess_default._next_auto_trace_path(transcript).parent, DEFAULT_AUTO_TRACE_DIR)


if __name__ == "__main__":
    unittest.main()
