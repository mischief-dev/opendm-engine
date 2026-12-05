"""P1 (CoS 4994): deploy/sprite/pool_fill.sh and pool_collect.sh, against a fake sprite CLI only."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FILL = REPO / "deploy/sprite/pool_fill.sh"
COLLECT = REPO / "deploy/sprite/pool_collect.sh"
FAKE = REPO / "tests/fixtures/fake_sprite.py"
OUTBOX = "/srv/srd-playtest/data/outbox"
SHA = "a" * 40


class _Pool(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "sprites").mkdir()
        bin_ = self.root / "bin"
        bin_.mkdir()
        (bin_ / "sprite").symlink_to(FAKE)
        self.env = {**os.environ, "SPRITE": str(bin_ / "sprite"), "FAKE_SPRITE_ROOT": str(self.root)}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def log(self) -> list[list[str]]:
        p = self.root / "log.jsonl"
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    def run_(self, *args: str, fail: str = "") -> subprocess.CompletedProcess:
        env = {**self.env, "FAKE_SPRITE_FAIL": fail}
        return subprocess.run(["bash", *map(str, args)], env=env, capture_output=True, text=True, timeout=60)

    def assert_never_destroys(self) -> None:
        for call in self.log():
            self.assertNotIn("destroy", call)
            self.assertFalse(call[0] == "exec" and "rm" in call, call)


class FillTests(_Pool):
    def fill(self, n: int = 2, fail: str = "") -> subprocess.CompletedProcess:
        tar, cfg = self.root / "app.tar", self.root / "gateway.json"
        tar.write_bytes(b"x")
        cfg.write_text("{}")
        return self.run_(FILL, "-o", "org", "-p", "demo-pool", "-n", str(n), "-l", "pool=demo", tar, cfg, SHA, fail=fail)

    def test_each_sprite_is_created_closed_installed_self_tested_and_checkpointed_clean(self) -> None:
        r = self.fill(2)
        self.assertEqual(r.returncode, 0, r.stderr)
        steps = [c for c in self.log() if c[0] != "list"]
        for name in ("demo-pool-01", "demo-pool-02"):
            mine = [c for c in steps if name in c or any(name in x for x in c)]
            kinds = [c[0] if c[0] != "api" else ("api-post" if "--data-binary" in c else "api-get") for c in mine]
            self.assertEqual(kinds, ["create", "api-post", "api-get", "file", "exec", "exec", "checkpoint"], mine)
            self.assertIn("pool=demo", mine[0])
            self.assertIn("setup.sh", " ".join(mine[4]))
            self.assertIn("--self-test", mine[5])
            self.assertEqual(mine[6][mine[6].index("--comment") + 1], "clean")
        self.assert_never_destroys()

    def test_a_second_run_skips_what_exists(self) -> None:
        self.assertEqual(self.fill(2).returncode, 0)
        before = len(self.log())
        r = self.fill(3)
        self.assertEqual(r.returncode, 0, r.stderr)
        new = self.log()[before:]
        self.assertEqual([c[-1] for c in new if c[0] == "create"], ["demo-pool-03"])
        self.assertIn("skipped 2 existing", r.stdout)

    def test_it_stops_at_the_first_failure(self) -> None:
        for fail in ("setup", "self-test", "readback"):
            with self.subTest(fail=fail):
                self.tearDown()
                self.setUp()
                r = self.fill(2, fail=fail)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("STOP", r.stderr)
                self.assertFalse(any(c[0] == "checkpoint" for c in self.log()))
                self.assertFalse(any(c[0] == "create" and c[-1] == "demo-pool-02" for c in self.log()))

    def test_bad_arguments_are_refused_before_any_call(self) -> None:
        tar = self.root / "app.tar"
        tar.write_bytes(b"x")
        r = self.run_(FILL, "-o", "org", "-p", "Demo Pool", "-n", "2", "-l", "pool=demo", tar, tar, SHA)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.log(), [])


def _session(outbox: Path, sid: str, *, done: bool = True, survey: dict | None = None, bad_sha: bool = False) -> str:
    outbox.mkdir(parents=True, exist_ok=True)
    db = outbox / f"{sid}.sqlite"
    con = sqlite3.connect(db)
    con.execute("create table events(turn_id integer, player_input text)")
    con.execute("insert into events values (1, 'look around')")
    con.commit()
    con.close()
    digest = hashlib.sha256(db.read_bytes()).hexdigest()
    (outbox / f"{sid}.sqlite.sha256").write_text(f"{'0' * 64 if bad_sha else digest}  {sid}.sqlite\n")
    if survey is not None:
        s = outbox / f"{sid}.survey.json"
        s.write_text(json.dumps(survey))
        (outbox / f"{sid}.survey.json.sha256").write_text(hashlib.sha256(s.read_bytes()).hexdigest() + "\n")
    if done:
        (outbox / f"{sid}.done").write_text("")
    return digest


class CollectTests(_Pool):
    def outbox(self, name: str) -> Path:
        return self.root / "sprites" / name / OUTBOX.lstrip("/")

    def collect(self, dest: Path) -> subprocess.CompletedProcess:
        return self.run_(COLLECT, "-o", "org", "-p", "demo-pool", "-d", dest)

    def test_finished_sessions_are_pulled_checked_and_written_privately(self) -> None:
        d1 = _session(self.outbox("demo-pool-01"), "s1")
        _session(self.outbox("demo-pool-02"), "s2", survey={"nps": 9})
        _session(self.outbox("demo-pool-02"), "s3", done=False)  # still being written: not yet
        (self.root / "sprites" / "other-01").mkdir()  # not in the pool
        dest = self.root / "collected"
        r = self.collect(dest)
        self.assertEqual(r.returncode, 0, r.stderr)
        demo = dest / "demo"
        self.assertEqual(sorted(p.name for p in demo.iterdir()), ["s1.json", "s1.sqlite", "s2.json", "s2.sqlite"])
        for p in (dest, demo):
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o700)
        for p in demo.iterdir():
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        side = json.loads((demo / "s1.json").read_text())
        self.assertEqual({k: side[k] for k in ("session_id", "sprite", "sha256", "survey")},
                         {"session_id": "s1", "sprite": "demo-pool-01", "sha256": d1, "survey": None})
        self.assertEqual(side["bytes"], (demo / "s1.sqlite").stat().st_size)
        self.assertEqual(json.loads((demo / "s2.json").read_text())["survey"], {"nps": 9})
        con = sqlite3.connect(f"file:{demo / 's1.sqlite'}?mode=ro", uri=True)
        self.assertEqual(con.execute("select player_input from events").fetchall(), [("look around",)])
        con.close()
        self.assertFalse(any(n.startswith(".collect") for n in os.listdir(dest)))
        self.assert_never_destroys()

    def test_a_second_run_changes_nothing(self) -> None:
        _session(self.outbox("demo-pool-01"), "s1")
        dest = self.root / "collected"
        self.assertEqual(self.collect(dest).returncode, 0)
        snap = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in (dest / "demo").iterdir()}
        r = self.collect(dest)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("0 new, 1 already collected", r.stdout)
        self.assertEqual({p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in (dest / "demo").iterdir()}, snap)

    def test_a_bad_sha_stops_and_writes_nothing(self) -> None:
        _session(self.outbox("demo-pool-01"), "s1", bad_sha=True)
        dest = self.root / "collected"
        r = self.collect(dest)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("sha256 mismatch", r.stderr)
        self.assertEqual(list((dest / "demo").iterdir()), [])

    def test_a_survey_without_a_matching_sha_stops(self) -> None:
        ob = self.outbox("demo-pool-01")
        _session(ob, "s1", survey={"nps": 3})
        (ob / "s1.survey.json").write_text('{"nps": 10}')
        r = self.collect(self.root / "collected")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("survey sha256 mismatch", r.stderr)

    def test_a_known_id_with_a_different_save_stops_and_keeps_both(self) -> None:
        ob = self.outbox("demo-pool-01")
        _session(ob, "s1")
        dest = self.root / "collected"
        self.assertEqual(self.collect(dest).returncode, 0)
        kept = (dest / "demo" / "s1.sqlite").read_bytes()
        con = sqlite3.connect(ob / "s1.sqlite")
        con.execute("insert into events values (2, 'again')")
        con.commit()
        con.close()
        (ob / "s1.sqlite.sha256").write_text(hashlib.sha256((ob / "s1.sqlite").read_bytes()).hexdigest() + "\n")
        r = self.collect(dest)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual((dest / "demo" / "s1.sqlite").read_bytes(), kept)
        self.assertTrue((ob / "s1.sqlite").exists())


    # ---- CoS 5198: the outbox is srdgw 0700; reads run as srdgw and fail loudly ----------

    def test_a_private_outbox_is_read_as_srdgw(self) -> None:
        _session(self.outbox("demo-pool-01"), "s1", survey={"nps": 7})
        self.env["FAKE_SPRITE_PRIVATE"] = "1"
        dest = self.root / "collected"
        r = self.collect(dest)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(p.name for p in (dest / "demo").iterdir()), ["s1.json", "s1.sqlite"])
        self.assertEqual(json.loads((dest / "demo" / "s1.json").read_text())["survey"], {"nps": 7})
        execs = [c[c.index("--") + 1:] for c in self.log() if c[0] == "exec"]
        self.assertTrue(execs)
        for cmd in execs:
            self.assertEqual(cmd[:4], ["sudo", "-n", "-u", "srdgw"], cmd)
        self.assertFalse(any(c[:2] == ["file", "pull"] for c in self.log()))

    def test_a_failed_listing_stops_the_run(self) -> None:
        _session(self.outbox("demo-pool-01"), "s1")
        r = self.run_(COLLECT, "-o", "org", "-p", "demo-pool", "-d", self.root / "collected", fail="sudo")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("demo-pool-01: can't list", r.stderr)
        self.assertNotIn("0 new", r.stdout)

    def test_a_missing_outbox_stops_the_run(self) -> None:
        (self.root / "sprites" / "demo-pool-01").mkdir()  # set up, but no data dir
        r = self.collect(self.root / "collected")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("can't list", r.stderr)


if __name__ == "__main__":
    unittest.main()
