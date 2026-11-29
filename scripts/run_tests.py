#!/usr/bin/env python3
"""Parallel Python 3.11+ stdlib test runner with per-shard isolation and parity checks.

Runs every discovered unittest module in an isolated fresh Python subprocess
(no fork state sharing) with its own TMPDIR, HOME, XDG dirs, and SRD_AUTO_TRACE_DIR
so nothing writes into the repository tree. Verifies test-count parity against
`unittest.TestLoader.discover()` and fails nonzero if any shard crashes, fails,
or collects 0 tests.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import fnmatch
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

# Keep parent and worker runs from writing __pycache__ into the repo tree.
sys.dont_write_bytecode = True

SCRIPT_PATH = Path(__file__).resolve()
REPO_ROOT = SCRIPT_PATH.parent.parent

# Relative weights (measured seconds on a 6-core machine) so the slowest test
# files always launch first in the worker pool. Unlisted files fall back to size.
SLOW_FILE_WEIGHTS: dict[str, float] = {
    "test_stage3_arena_integrity.py": 104.0,
    "test_stage4_mutation.py": 55.0,
    "test_stage3_surfaces.py": 34.0,
    "test_stage3_arena_runner.py": 33.0,
    "test_check_site.py": 31.0,
    "test_stage4_dst_fuzz.py": 25.0,
    "test_narration_hooks.py": 24.0,
    "test_m6_web_builder.py": 19.0,
    "test_m6_bounds_terrain.py": 19.0,
    "test_runtime_engine.py": 17.0,
    "test_stage4_engine_hardening.py": 16.0,
    "test_stage2_combat_engine.py": 15.0,
    "test_stage4_human_play.py": 15.0,
    "test_m6_class_features.py": 14.0,
    "test_stage5_web_tabletop.py": 12.0,
}


def _iter_tests(suite: unittest.TestSuite) -> list[unittest.TestCase]:
    tests: list[unittest.TestCase] = []
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            tests.extend(_iter_tests(item))
        else:
            tests.append(item)
    return tests


def _is_failed_test(test: unittest.TestCase) -> bool:
    return type(test).__name__ in ("_FailedTest", "ModuleImportFailure", "LoadTestsFailure")


def _extract_failed_test_message(test: unittest.TestCase) -> str:
    exc = getattr(test, "_exception", None)
    if exc is not None:
        return f"{test.id()}: {exc}"
    return test.id()


def find_test_files(start_dir: Path, pattern: str) -> list[Path]:
    """Find test files matching unittest.TestLoader.discover() directory rules."""
    start = start_dir.resolve()
    found: list[Path] = []

    def _walk(directory: Path, is_root: bool) -> None:
        if not is_root and not (directory / "__init__.py").is_file():
            return
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for entry in entries:
            if entry.is_file():
                if fnmatch.fnmatch(entry.name, pattern):
                    found.append(entry)
            elif entry.is_dir():
                if entry.name.startswith(".") or entry.name == "__pycache__":
                    continue
                if entry.name.isidentifier():
                    _walk(entry, is_root=False)

    _walk(start, is_root=True)
    return found


def file_schedule_weight(path: Path) -> float:
    """Return a scheduling priority weight (larger = start earlier)."""
    if path.name in SLOW_FILE_WEIGHTS:
        return 1_000_000.0 + SLOW_FILE_WEIGHTS[path.name]
    try:
        return float(path.stat().st_size)
    except OSError:
        return 0.0


def order_files_for_scheduling(files: list[Path]) -> list[Path]:
    """Order files heaviest-first (LPT) for balanced parallel execution."""
    return sorted(files, key=lambda p: (-file_schedule_weight(p), p.as_posix()))


def _build_isolated_env(shard_root: Path, start_dir: Path, top_level_dir: Path) -> dict[str, str]:
    tmp_dir = shard_root / "tmp"
    home_dir = shard_root / "home"
    cache_dir = home_dir / ".cache"
    config_dir = home_dir / ".config"
    data_dir = home_dir / ".local/share"
    trace_dir = shard_root / "traces"
    for directory in (tmp_dir, home_dir, cache_dir, config_dir, data_dir, trace_dir):
        directory.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["TMPDIR"] = str(tmp_dir)
    env["TEMP"] = str(tmp_dir)
    env["TMP"] = str(tmp_dir)
    env["HOME"] = str(home_dir)
    env["USERPROFILE"] = str(home_dir)
    env["XDG_CACHE_HOME"] = str(cache_dir)
    env["XDG_CONFIG_HOME"] = str(config_dir)
    env["XDG_DATA_HOME"] = str(data_dir)
    env["SRD_AUTO_TRACE_DIR"] = str(trace_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    py_paths: list[str] = []
    project_root = top_level_dir.parent if (top_level_dir == start_dir and (start_dir / "__init__.py").is_file()) else top_level_dir
    for candidate in (
        project_root / "src",
        project_root,
        top_level_dir,
        start_dir,
    ):
        if candidate.is_dir():
            s = str(candidate)
            if s not in py_paths:
                py_paths.append(s)
    existing = env.get("PYTHONPATH", "")
    if existing:
        for entry in existing.split(os.pathsep):
            if entry and entry not in py_paths:
                py_paths.append(entry)
    env["PYTHONPATH"] = os.pathsep.join(py_paths)
    return env


class _StructuredTestResult(unittest.TestResult):
    def __init__(self) -> None:
        super().__init__()
        self._started: set[str] = set()
        self.unstarted_skips: int = 0

    def startTest(self, test: unittest.TestCase) -> None:
        self._started.add(test.id())
        super().startTest(test)

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        if test.id() not in self._started:
            self.unstarted_skips += 1
        super().addSkip(test, reason)


def _run_discover_mode(start_dir: Path, pattern: str, top_level_dir: Path, result_file: Path) -> int:
    loader = unittest.TestLoader()
    suite = loader.discover(
        start_dir=str(start_dir),
        pattern=pattern,
        top_level_dir=str(top_level_dir),
    )
    tests = _iter_tests(suite)
    import_errors = [_extract_failed_test_message(t) for t in tests if _is_failed_test(t)]
    payload = {
        "discovered": len(tests) - len(import_errors),
        "raw_count": suite.countTestCases(),
        "import_errors": import_errors,
    }
    result_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return 1 if import_errors else 0


def _run_worker_mode(
    test_file: Path,
    top_level_dir: Path,
    result_file: Path,
) -> int:
    t0 = time.monotonic()
    loader = unittest.TestLoader()
    suite = loader.discover(
        start_dir=str(test_file.parent),
        pattern=test_file.name,
        top_level_dir=str(top_level_dir),
    )
    tests = _iter_tests(suite)
    import_errors = [_extract_failed_test_message(t) for t in tests if _is_failed_test(t)]
    collected = len(tests) - len(import_errors)

    result = _StructuredTestResult()
    if not import_errors and collected > 0:
        suite.run(result)

    elapsed = time.monotonic() - t0
    payload = {
        "file": str(test_file),
        "collected": collected,
        "tests_run": result.testsRun,
        "unstarted_skips": result.unstarted_skips,
        "skipped": [[t.id(), reason] for t, reason in result.skipped],
        "failures": [[t.id(), tb] for t, tb in result.failures],
        "errors": [[t.id(), tb] for t, tb in result.errors],
        "expected_failures": [[t.id(), tb] for t, tb in result.expectedFailures],
        "unexpected_successes": [t.id() for t in result.unexpectedSuccesses],
        "import_errors": import_errors,
        "duration_s": round(elapsed, 4),
    }
    result_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    ok = (
        not import_errors
        and collected > 0
        and result.wasSuccessful()
    )
    return 0 if ok else 1


def _run_discover_subprocess(
    run_tmp: Path,
    start_dir: Path,
    pattern: str,
    top_level_dir: Path,
) -> dict[str, Any]:
    discover_root = run_tmp / "discover"
    env = _build_isolated_env(discover_root, start_dir, top_level_dir)
    work_cwd = top_level_dir.parent if (top_level_dir == start_dir and (start_dir / "__init__.py").is_file()) else top_level_dir
    result_file = discover_root / "discover.json"
    cmd = [
        sys.executable,
        "-B",
        str(SCRIPT_PATH),
        "--discover",
        "--start-dir",
        str(start_dir),
        "--pattern",
        pattern,
        "--top-level-dir",
        str(top_level_dir),
        "--result-file",
        str(result_file),
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(work_cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    data: dict[str, Any] = {}
    if result_file.is_file():
        data = json.loads(result_file.read_text(encoding="utf-8"))
    data["returncode"] = proc.returncode
    data["stdout"] = proc.stdout
    data["stderr"] = proc.stderr
    return data


def _run_file_shard(
    idx: int,
    test_file: Path,
    run_tmp: Path,
    start_dir: Path,
    top_level_dir: Path,
) -> dict[str, Any]:
    shard_root = run_tmp / f"shard_{idx:03d}_{test_file.stem}"
    env = _build_isolated_env(shard_root, start_dir, top_level_dir)
    work_cwd = top_level_dir.parent if (top_level_dir == start_dir and (start_dir / "__init__.py").is_file()) else top_level_dir
    result_file = shard_root / "result.json"
    cmd = [
        sys.executable,
        "-B",
        str(SCRIPT_PATH),
        "--worker",
        "--file",
        str(test_file),
        "--top-level-dir",
        str(top_level_dir),
        "--result-file",
        str(result_file),
    ]
    t0 = time.monotonic()
    proc = subprocess.run(
        cmd,
        cwd=str(work_cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    wall = time.monotonic() - t0
    if result_file.is_file():
        data = json.loads(result_file.read_text(encoding="utf-8"))
    else:
        data = {
            "file": str(test_file),
            "collected": 0,
            "tests_run": 0,
            "unstarted_skips": 0,
            "skipped": [],
            "failures": [],
            "errors": [],
            "expected_failures": [],
            "unexpected_successes": [],
            "import_errors": [],
            "duration_s": round(wall, 4),
            "missing_result": True,
        }
    data["wall_s"] = round(wall, 4)
    data["returncode"] = proc.returncode
    data["stdout"] = proc.stdout
    data["stderr"] = proc.stderr
    return data


def _resolve_top_level_dir(start_dir: Path, top_level_arg: str | None) -> Path:
    if top_level_arg:
        return Path(top_level_arg).resolve()
    # Match `python -m unittest discover -s <start_dir>` default: top_level_dir == start_dir.
    return start_dir.resolve()


def run_parallel_suite(
    start_dir: Path,
    *,
    pattern: str = "test_*.py",
    top_level_dir: Path | None = None,
    workers: int | None = None,
    show_timings: bool = False,
    quiet: bool = False,
) -> tuple[int, dict[str, Any]]:
    start_resolved = start_dir.resolve()
    top_resolved = top_level_dir.resolve() if top_level_dir else _resolve_top_level_dir(start_resolved, None)

    files = find_test_files(start_resolved, pattern)
    if not files:
        print(f"ERROR: no test files matched '{pattern}' under {start_resolved}", file=sys.stderr)
        return 1, {"error": "no_test_files"}

    ordered_files = order_files_for_scheduling(files)
    worker_count = workers if workers is not None else (os.cpu_count() or 1)
    worker_count = max(1, min(worker_count, len(ordered_files)))

    t_start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="srd-tests-") as tmp_root_str:
        run_tmp = Path(tmp_root_str)
        discover_info = _run_discover_subprocess(run_tmp, start_resolved, pattern, top_resolved)

        shard_results: list[dict[str, Any]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = [
                pool.submit(_run_file_shard, idx, path, run_tmp, start_resolved, top_resolved)
                for idx, path in enumerate(ordered_files)
            ]
            for fut in concurrent.futures.as_completed(futures):
                shard_results.append(fut.result())

    wall_total = time.monotonic() - t_start
    shard_results.sort(key=lambda r: r["file"])

    total_collected = sum(int(r.get("collected", 0)) for r in shard_results)
    total_run = sum(int(r.get("tests_run", 0)) for r in shard_results)
    total_unstarted_skips = sum(int(r.get("unstarted_skips", 0)) for r in shard_results)
    total_skipped = sum(len(r.get("skipped", [])) for r in shard_results)
    total_expected_failures = sum(len(r.get("expected_failures", [])) for r in shard_results)
    total_cpu_s = sum(float(r.get("duration_s", 0.0)) for r in shard_results)

    failures: list[tuple[str, str, str]] = []
    errors: list[tuple[str, str, str]] = []
    unexpected_successes: list[tuple[str, str]] = []
    import_errors: list[tuple[str, str]] = []
    zero_test_shards: list[str] = []
    crashed_shards: list[dict[str, Any]] = []

    for r in shard_results:
        rel = _display_path(Path(r["file"]), top_resolved)
        for test_id, tb in r.get("failures", []):
            failures.append((rel, test_id, tb))
        for test_id, tb in r.get("errors", []):
            errors.append((rel, test_id, tb))
        for test_id in r.get("unexpected_successes", []):
            unexpected_successes.append((rel, test_id))
        for msg in r.get("import_errors", []):
            import_errors.append((rel, msg))
        if r.get("missing_result"):
            crashed_shards.append(r)
        elif int(r.get("collected", 0)) == 0 and not r.get("import_errors"):
            zero_test_shards.append(rel)
        elif (
            int(r.get("returncode", 1)) != 0
            and not r.get("failures")
            and not r.get("errors")
            and not r.get("unexpected_successes")
            and not r.get("import_errors")
        ):
            crashed_shards.append(r)

    discover_import_errors: list[str] = list(discover_info.get("import_errors", []))
    discover_failed = int(discover_info.get("returncode", 1)) != 0 and not discover_import_errors
    expected_discovered = int(discover_info.get("discovered", -1))

    parity_issues: list[str] = []
    if discover_failed:
        parity_issues.append(
            f"discovery subprocess exited {discover_info.get('returncode')}: {discover_info.get('stderr', '').strip()}"
        )
    elif not discover_import_errors and not import_errors and not crashed_shards:
        if total_collected != expected_discovered:
            parity_issues.append(
                f"collected count mismatch: parallel shards collected {total_collected}, "
                f"unittest discover collected {expected_discovered}"
            )
        if not errors and (total_run + total_unstarted_skips) != expected_discovered:
            parity_issues.append(
                f"executed count mismatch: ran {total_run} (+{total_unstarted_skips} class/module skips), "
                f"expected {expected_discovered}"
            )

    failed = bool(
        failures
        or errors
        or unexpected_successes
        or import_errors
        or discover_import_errors
        or zero_test_shards
        or crashed_shards
        or parity_issues
    )

    if failed:
        _print_failure_report(
            top_resolved=top_resolved,
            failures=failures,
            errors=errors,
            unexpected_successes=unexpected_successes,
            import_errors=import_errors,
            discover_import_errors=discover_import_errors,
            zero_test_shards=zero_test_shards,
            crashed_shards=crashed_shards,
            parity_issues=parity_issues,
            shard_results=shard_results,
        )

    if show_timings or (not quiet and not failed):
        if show_timings:
            slowest = sorted(shard_results, key=lambda r: float(r.get("duration_s", 0.0)), reverse=True)[:10]
            print("Slowest shards:")
            for r in slowest:
                rel = _display_path(Path(r["file"]), top_resolved)
                print(f"  {float(r.get('duration_s', 0.0)):6.2f}s  ({int(r.get('tests_run', 0)):3d} tests)  {rel}")

    status_parts = [f"parity={total_collected}/{expected_discovered}"]
    if total_skipped:
        status_parts.append(f"skipped={total_skipped}")
    if total_expected_failures:
        status_parts.append(f"expected_failures={total_expected_failures}")
    if failures:
        status_parts.append(f"failures={len(failures)}")
    if errors:
        status_parts.append(f"errors={len(errors)}")
    if unexpected_successes:
        status_parts.append(f"unexpected_successes={len(unexpected_successes)}")
    if zero_test_shards:
        status_parts.append(f"zero_test_shards={len(zero_test_shards)}")
    if crashed_shards:
        status_parts.append(f"crashed_shards={len(crashed_shards)}")
    if parity_issues:
        status_parts.append("parity_mismatch=1")

    verdict = "FAILED" if failed else "OK"
    print(
        f"Ran {total_run} tests across {len(shard_results)} shards ({worker_count} workers) "
        f"in {wall_total:.2f}s (cpu {total_cpu_s:.2f}s) — {verdict} ({', '.join(status_parts)})"
    )

    summary = {
        "ok": not failed,
        "shards": len(shard_results),
        "workers": worker_count,
        "collected": total_collected,
        "expected_discovered": expected_discovered,
        "tests_run": total_run,
        "skipped": total_skipped,
        "expected_failures": total_expected_failures,
        "failures": len(failures),
        "errors": len(errors),
        "unexpected_successes": len(unexpected_successes),
        "zero_test_shards": zero_test_shards,
        "crashed_shards": [r["file"] for r in crashed_shards],
        "parity_issues": parity_issues,
        "wall_s": round(wall_total, 4),
        "cpu_s": round(total_cpu_s, 4),
    }
    return (1 if failed else 0), summary


def _display_path(path: Path, top_level_dir: Path) -> str:
    try:
        return path.resolve().relative_to(top_level_dir.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _print_failure_report(
    *,
    top_resolved: Path,
    failures: list[tuple[str, str, str]],
    errors: list[tuple[str, str, str]],
    unexpected_successes: list[tuple[str, str]],
    import_errors: list[tuple[str, str]],
    discover_import_errors: list[str],
    zero_test_shards: list[str],
    crashed_shards: list[dict[str, Any]],
    parity_issues: list[str],
    shard_results: list[dict[str, Any]],
) -> None:
    sep = "=" * 70
    out = sys.stderr

    for msg in discover_import_errors:
        print(f"{sep}\nDISCOVER IMPORT ERROR: {msg}", file=out)
    for rel, msg in import_errors:
        print(f"{sep}\nIMPORT ERROR ({rel}): {msg}", file=out)
    for rel in zero_test_shards:
        print(f"{sep}\nZERO TESTS COLLECTED: {rel}", file=out)
    for r in crashed_shards:
        rel = _display_path(Path(r["file"]), top_resolved)
        print(f"{sep}\nSHARD CRASHED ({rel}, exit={r.get('returncode')})", file=out)
        if r.get("stdout"):
            print(f"--- stdout ---\n{r['stdout'].rstrip()}", file=out)
        if r.get("stderr"):
            print(f"--- stderr ---\n{r['stderr'].rstrip()}", file=out)
    for rel, test_id, tb in errors:
        print(f"{sep}\nERROR: {test_id} [{rel}]\n{'-' * 70}\n{tb.rstrip()}", file=out)
    for rel, test_id, tb in failures:
        print(f"{sep}\nFAIL: {test_id} [{rel}]\n{'-' * 70}\n{tb.rstrip()}", file=out)
    for rel, test_id in unexpected_successes:
        print(f"{sep}\nUNEXPECTED SUCCESS: {test_id} [{rel}]", file=out)
    for issue in parity_issues:
        print(f"{sep}\nPARITY ERROR: {issue}", file=out)

    failing_names: list[str] = []
    failing_names.extend(test_id for _, test_id, _ in errors)
    failing_names.extend(test_id for _, test_id, _ in failures)
    failing_names.extend(test_id for _, test_id in unexpected_successes)
    if failing_names:
        print(f"{sep}\nFailing tests ({len(failing_names)}):", file=out)
        for name in failing_names:
            print(f"  - {name}", file=out)

    # Emit captured stderr from shards that had failures/errors if non-empty.
    for r in shard_results:
        if r.get("failures") or r.get("errors") or r.get("import_errors"):
            stderr_txt = (r.get("stderr") or "").strip()
            if stderr_txt:
                rel = _display_path(Path(r["file"]), top_resolved)
                print(f"--- shard stderr ({rel}) ---\n{stderr_txt}", file=out)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Parallel Python stdlib unittest runner.")
    parser.add_argument("-s", "--start-dir", default=str(REPO_ROOT / "tests"), help="Directory to discover tests in.")
    parser.add_argument("-p", "--pattern", default="test_*.py", help="Filename pattern for test modules.")
    parser.add_argument("-t", "--top-level-dir", default=None, help="Top-level directory of the project.")
    parser.add_argument("-j", "--workers", type=int, default=None, help="Worker process count (default: CPU count).")
    parser.add_argument("--timings", action="store_true", help="Print the 10 slowest test shards.")
    parser.add_argument("-q", "--quiet", action="store_true", help="Only print the summary line (or failures).")
    # Internal subprocess modes:
    parser.add_argument("--discover", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--file", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--result-file", default=None, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.discover:
        if not args.result_file:
            raise SystemExit("--discover requires --result-file")
        start_dir = Path(args.start_dir).resolve()
        top_level_dir = _resolve_top_level_dir(start_dir, args.top_level_dir)
        return _run_discover_mode(start_dir, args.pattern, top_level_dir, Path(args.result_file))

    if args.worker:
        if not args.file or not args.result_file:
            raise SystemExit("--worker requires --file and --result-file")
        test_file = Path(args.file).resolve()
        top_level_dir = (
            Path(args.top_level_dir).resolve()
            if args.top_level_dir
            else _resolve_top_level_dir(test_file.parent, None)
        )
        return _run_worker_mode(test_file, top_level_dir, Path(args.result_file))

    start_dir = Path(args.start_dir)
    top_level_dir = Path(args.top_level_dir) if args.top_level_dir else None
    code, _ = run_parallel_suite(
        start_dir,
        pattern=args.pattern,
        top_level_dir=top_level_dir,
        workers=args.workers,
        show_timings=args.timings,
        quiet=args.quiet,
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
