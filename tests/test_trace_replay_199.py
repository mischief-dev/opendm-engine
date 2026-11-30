"""#199: every committed trace replays, or is a pinned legacy-engine trace that fails exactly as recorded."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts import check_trace_replay as ctr

ROOT = Path(__file__).resolve().parent.parent
SESSIONS = ROOT / "examples" / "sessions"
LEGACY = SESSIONS / "legacy-engine"
GOBLIN = "2026-11-27-goblin-nl-1.trace.json"
BRAM = "2026-11-27-arena-1.sonnet-goblin-10.trace.json"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


class CommittedTracesTests(unittest.TestCase):
    """The CI guard itself: the real repository is exactly as pinned."""

    def test_repository_traces_match_their_pins(self) -> None:
        out = io.StringIO()
        problems = ctr.check(ROOT, out=out)
        self.assertEqual(problems, [], "\n".join(problems))
        self.assertIn("legacy  examples/sessions/legacy-engine/", out.getvalue())

    def test_manifest_lists_exactly_the_six_legacy_traces(self) -> None:
        manifest = ctr.load_manifest(ROOT)
        on_disk = sorted(p.name for p in LEGACY.glob("*.trace.json"))
        self.assertEqual(sorted(manifest["traces"]), on_disk)
        self.assertEqual(len(on_disk), 6)
        for name, entry in manifest["traces"].items():
            with self.subTest(trace=name):
                self.assertRegex(entry["sha256"], r"^[0-9a-f]{64}$")
                self.assertIsInstance(entry["first_divergent_seq"], int)


class FirstDivergenceTests(unittest.TestCase):
    def _a(self, seq: int, intent: str, events: tuple[str, ...] = ()) -> dict:
        return {"seq": seq, "actor_id": "pc", "intent": {"type": intent}, "events": [{"type": e} for e in events]}

    def test_identical_lists_have_no_divergence(self) -> None:
        acts = [self._a(1, "move"), self._a(2, "attack")]
        self.assertIsNone(ctr.first_divergence(acts, json.loads(json.dumps(acts))))

    def test_intent_or_event_change_reports_its_seq(self) -> None:
        a = [self._a(1, "move"), self._a(2, "attack", ("hit",))]
        self.assertEqual(ctr.first_divergence(a, [self._a(1, "move"), self._a(2, "end_turn")]), 2)
        self.assertEqual(ctr.first_divergence(a, [self._a(1, "move"), self._a(2, "attack", ("miss",))]), 2)

    def test_a_prefix_diverges_at_the_first_extra_action(self) -> None:
        a = [self._a(1, "move"), self._a(2, "attack")]
        self.assertEqual(ctr.first_divergence(a, a[:1]), 2)
        self.assertEqual(ctr.first_divergence(a[:1], a), 2)


class GuardTests(unittest.TestCase):
    """The guard fails closed on each kind of drift, in a throwaway git repo."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        (self.repo / ctr.LEGACY_DIR).mkdir(parents=True)
        _git(self.repo, "init", "-q")
        shutil.copy(SESSIONS / GOBLIN, self.repo / "examples" / "sessions" / GOBLIN)
        shutil.copy(LEGACY / BRAM, self.repo / ctr.LEGACY_DIR / BRAM)
        real = ctr.load_manifest(ROOT)
        self.manifest = {"schema": 1, "traces": {BRAM: dict(real["traces"][BRAM])}}
        self._write_manifest()
        _git(self.repo, "add", "-A")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_manifest(self) -> None:
        (self.repo / ctr.MANIFEST).write_text(json.dumps(self.manifest), encoding="utf-8")

    def _check(self, **kw) -> list[str]:
        return ctr.check(self.repo, out=io.StringIO(), **kw)

    def test_clean_copy_passes(self) -> None:
        self.assertEqual(self._check(), [])

    def test_moved_divergence_fails_and_update_repins_it(self) -> None:
        self.manifest["traces"][BRAM]["first_divergent_seq"] = 99
        self._write_manifest()
        problems = self._check()
        self.assertEqual(len(problems), 1)
        self.assertIn("first_divergent_seq 99 -> 1", problems[0])
        self.assertIn("doff_shield", problems[0])  # names the rejection, so the reviewer can check the reason
        self.assertEqual(self._check(update=True), [])
        self.assertEqual(ctr.load_manifest(self.repo)["traces"][BRAM]["first_divergent_seq"], 1)
        self.assertEqual(self._check(), [])

    def test_edited_legacy_trace_fails(self) -> None:
        path = self.repo / ctr.LEGACY_DIR / BRAM
        path.write_bytes(path.read_bytes() + b"\n")
        problems = self._check()
        self.assertEqual(len(problems), 1)
        self.assertIn("sha256", problems[0])

    def test_unlisted_legacy_trace_fails(self) -> None:
        self.manifest["traces"] = {}
        self._write_manifest()
        problems = self._check()
        self.assertTrue(any("has no entry" in p for p in problems), problems)
        # --update never invents a reason for an unlisted trace.
        self.assertTrue(any("has no entry" in p for p in self._check(update=True)))

    def test_orphan_manifest_entry_fails(self) -> None:
        self.manifest["traces"]["gone.trace.json"] = dict(self.manifest["traces"][BRAM])
        self._write_manifest()
        self.assertTrue(any("gone.trace.json has no committed trace" in p for p in self._check()))

    def test_legacy_trace_that_replays_again_must_be_promoted(self) -> None:
        shutil.copy(SESSIONS / GOBLIN, self.repo / ctr.LEGACY_DIR / GOBLIN)
        self.manifest["traces"][GOBLIN] = {"reason": "x", "issues": [1], "sha256": "", "first_divergent_seq": 0}
        self._write_manifest()
        _git(self.repo, "add", "-A")
        self.assertTrue(any("replays again" in p for p in self._check()))

    def test_non_legacy_trace_that_fails_replay_fails(self) -> None:
        shutil.copy(LEGACY / BRAM, self.repo / "examples" / "sessions" / BRAM)
        _git(self.repo, "add", "-A")
        problems = self._check()
        self.assertEqual(len(problems), 1)
        self.assertIn(f"examples/sessions/{BRAM}: does not replay", problems[0])

    def test_untracked_trace_is_ignored(self) -> None:
        shutil.copy(LEGACY / BRAM, self.repo / "examples" / "sessions" / BRAM)
        self.assertEqual(self._check(), [])

    def test_manifest_entry_needs_a_reason_and_issues(self) -> None:
        for bad in ({"reason": "", "issues": [1]}, {"reason": "x", "issues": []}, {"reason": "x", "issues": [True]}):
            with self.subTest(bad=bad):
                self.manifest["traces"][BRAM] = bad
                self._write_manifest()
                with self.assertRaises(ctr.TraceCheckError):
                    self._check()


if __name__ == "__main__":
    unittest.main()
