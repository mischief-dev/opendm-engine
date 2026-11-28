"""#126: replay keeps a PC's Magic Initiate picks (feat_spellcasting) and their remaining free casts.

`_combatant_to_start_entry` rebuilt PCs without `feat_spellcasting`, so the replayed final state lacked it and the
digest differed. `dungeon-replay` reported MISMATCH on any custom scenario with a Magic Initiate PC even though
every event matched.
"""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path
from typing import Any

from srd2024.arena import HeuristicTacticalDriver, replay_match, run_match
from srd2024.arena.runner import _combatant_to_start_entry
from srd2024.engine.combat import step
from srd2024.engine.store import RulesStore

_ALDRIC = json.loads(
    (Path(__file__).resolve().parents[1] / "examples" / "characters" / "aldric-paladin-1.json").read_text("utf-8")
)
_MI_CLERIC = {"feat": "magic-initiate", "list": "cleric", "ability": "wis",
              "cantrips": ["guidance", "sacred-flame"], "spell": "healing-word"}


def _scenario() -> dict[str, Any]:
    spec = copy.deepcopy(_ALDRIC)
    spec["feat_spells"] = [copy.deepcopy(_MI_CLERIC)]
    return {
        "id": "mi-replay-126", "name": "Magic Initiate replay", "description": "Custom: a Magic Initiate PC.",
        "tier": 1, "party_level": 1, "max_rounds": 6,
        "party": [{"id": "pc-aldric", "spec": spec, "position": {"x": 0, "y": 0}}],
        "enemies": [{"id": "goblin-1", "monster": "goblin-warrior", "name": "Goblin", "position": {"x": 20, "y": 0}}],
    }


class TestReplayFeatSpellcasting(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def _match(self, seed: int) -> dict[str, Any]:
        r = self.rules
        return run_match(_scenario(), party_driver=HeuristicTacticalDriver(r), enemy_driver=HeuristicTacticalDriver(r),
                         rules=r, seed=seed)

    def test_custom_magic_initiate_match_replays(self) -> None:
        for seed in (1, 2, 3):
            with self.subTest(seed=seed):
                t = self._match(seed)
                self.assertTrue(t["initial_state"]["combatants"]["pc-aldric"].get("feat_spellcasting"))
                rep = replay_match(t, self.rules)
                self.assertTrue(rep["deterministic_match"], rep.get("diffs"))

    def test_start_entry_round_trips_the_combatant_with_spent_free_casts(self) -> None:
        t = self._match(1)
        init = copy.deepcopy(t["initial_state"])
        comb = init["combatants"]["pc-aldric"]
        comb["feat_spellcasting"][0]["free_casts"] = {"healing-word": 0}  # e.g. spent in an earlier room
        entries = [_combatant_to_start_entry(c) for c in init["combatants"].values()]
        rebuilt = step(None, {"type": "start_encounter", "seed": 1, "combatants": entries}, self.rules)["state"]
        self.assertEqual(rebuilt["combatants"]["pc-aldric"]["feat_spellcasting"], comb["feat_spellcasting"])


if __name__ == "__main__":
    unittest.main()
