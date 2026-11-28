"""#124: scripts/audit_arena_trace.py audits schema "5" dungeon traces.

It used to crash with KeyError 'initial_state'. Now each room is audited with the same checks as a single-encounter
trace, and each Short Rest between rooms is checked against the rooms around it.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from tests.helpers import REPO_ROOT

AUDIT = REPO_ROOT / "scripts" / "audit_arena_trace.py"
FIXTURE = REPO_ROOT / "web" / "tests" / "fixtures" / "ashfall-keep-42.trace.json"


def _run(*paths: Path) -> tuple[int, str]:
    proc = subprocess.run([sys.executable, str(AUDIT), *map(str, paths)], capture_output=True, text=True, cwd=REPO_ROOT)
    return proc.returncode, proc.stdout + proc.stderr


def _failing_rules(out: str) -> list[str]:
    return [line.split("bad", 1)[1].strip() for line in out.splitlines() if line.startswith("FAIL")]


class TestAuditDungeonTrace(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.trace = json.loads(FIXTURE.read_text(encoding="utf-8"))
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)

    def _write(self, name: str, data: dict[str, Any]) -> Path:
        p = Path(self.tmp.name) / name
        p.write_text(json.dumps(data), encoding="utf-8")
        return p

    def _rest_pc(self, t: dict[str, Any], cid: str, rest_index: int = 1) -> dict[str, Any]:
        return t["rests"][rest_index]["per_pc"][cid]

    def test_committed_dungeon_fixture_audits_clean(self) -> None:
        self.assertEqual(self.trace["kind"], "dungeon_trace")
        self.assertEqual(str(self.trace["schema_version"]), "5")
        code, out = _run(FIXTURE)
        self.assertEqual(code, 0, out)
        self.assertNotIn("Traceback", out)
        for rule in (
            "Dungeon trace has its rooms",
            "Short Rest HP = min(max, before + sum(max(1, roll + CON)))",
            "Short Rest spends 0..remaining Hit Dice",
            "Short Rest restores only short-rest resources, within what was used",
            "Arcane Recovery: unused, slot levels <= budget, no slot above level 5",
            "Next room starts from the post-rest HP",
            "hit iff nat20 or (not nat1 and total >= AC)",  # the room-level checks ran too
        ):
            self.assertRegex(out, rf" ok \s+\d+ checks\s+0 bad  {__import__('re').escape(rule)}\n", rule)

    def test_rest_healing_and_next_room_tampering_is_caught(self) -> None:
        t = copy.deepcopy(self.trace)
        pc = self._rest_pc(t, "pc-kaelen")  # spent 5 Hit Dice from 0 HP in the fixture
        self.assertEqual(pc["hit_dice_spent"], 5)
        pc["hp_after"] += 3
        code, out = _run(self._write("heal.json", t))
        self.assertEqual(code, 1)
        failing = _failing_rules(out)
        self.assertIn("Short Rest HP = min(max, before + sum(max(1, roll + CON)))", failing)
        self.assertIn("Next room starts from the post-rest HP", failing)
        self.assertIn("rest-after-room2", out)

    def test_overspent_hit_dice_and_bad_rolls_are_caught(self) -> None:
        t = copy.deepcopy(self.trace)
        pc = self._rest_pc(t, "pc-kaelen")
        pc["hit_dice_spent"] = 6
        pc["hit_dice_rolls"] = pc["hit_dice_rolls"] + [9]
        code, out = _run(self._write("hd.json", t))
        self.assertEqual(code, 1)
        failing = _failing_rules(out)
        self.assertIn("Short Rest spends 0..remaining Hit Dice", failing)
        self.assertIn("Short Rest has one roll per Hit Die, each 1..die", failing)

    def test_long_rest_resource_on_a_short_rest_is_caught(self) -> None:
        t = copy.deepcopy(self.trace)
        self._rest_pc(t, "pc-aldric", 0)["resources_recovered"]["lay_on_hands"] = 5
        code, out = _run(self._write("res.json", t))
        self.assertEqual(code, 1)
        self.assertIn("Short Rest restores only short-rest resources, within what was used", _failing_rules(out))

    def test_room_events_are_audited_with_room_labels(self) -> None:
        t = copy.deepcopy(self.trace)
        room = t["rooms"][1]
        for a in room["actions"]:
            dmg = next((e for e in a.get("events") or [] if e["type"] == "damage_applied" and e.get("hp_before", 0) > 2), None)
            if dmg:
                dmg["hp_after"] = dmg["hp_before"] + 50  # damage that heals
                break
        code, out = _run(self._write("room.json", t))
        self.assertEqual(code, 1)
        self.assertIn("hp_after = max(0, before - hp_damage)", _failing_rules(out))
        self.assertIn("#room2:guardroom", out)

    def test_single_encounter_traces_still_audit(self) -> None:
        sessions = sorted((REPO_ROOT / "examples" / "sessions").glob("*.trace.json"))
        self.assertTrue(sessions)
        code, out = _run(*sessions)
        self.assertEqual(code, 0, out)
        self.assertNotIn("Dungeon trace has its rooms", out)


if __name__ == "__main__":
    unittest.main()
