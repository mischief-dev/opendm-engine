"""#129b: human seats choose whether the engine casts Reactions for them; AI seats use "conserve".

Before, Shield fired automatically for human-controlled seats with no choice, even on small non-lethal hits.
Interactive sessions now put a `reaction_policy` in every seat's start entry (#129a reads it):
- human seats get `human_reactions`, default "manual": no reaction spell (Shield) is cast for you, while Opportunity
  Attacks and Parry still happen. "conserve" and "auto" opt in, and "none" turns every reaction off;
- AI seats get "conserve" (Shield only on big hits, keeps the last slot; Patrick, Nov 28).
It lands in initial_state, so replay rebuilds the same policies.
"""

from __future__ import annotations

import unittest
from typing import Any

from srd2024.arena import replay_match
from srd2024.arena.session import run_interactive_session
from srd2024.engine.store import RulesStore
from srd2024.runtime.arena_bridge import build_arena_parser


def _shields_by(t: dict[str, Any], cid: str) -> int:
    return sum(1 for a in t["actions"] for e in a["events"]
               if e.get("type") == "spell_cast" and e.get("actor_id") == cid and e.get("spell") == "shield")


class TestHumanReactions(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def _play(self, seed: int, **kw: Any) -> dict[str, Any]:
        # Talia (Wizard, Shield prepared) is the human seat and only ends her turns; the goblins attack her.
        return run_interactive_session("goblin-ambush", rules=self.rules, play_as="pc-talia",
                                       input_fn=lambda _p: "e", output_fn=lambda _m: None, seed=seed,
                                       max_rounds=3, **kw)

    def test_seat_policies_land_in_initial_state_and_config(self) -> None:
        t = self._play(1)
        pols = {cid: c.get("reaction_policy") for cid, c in t["initial_state"]["combatants"].items()}
        self.assertEqual(pols.pop("pc-talia"), "manual")
        self.assertEqual(set(pols.values()), {"conserve"})
        self.assertEqual(t["config"]["human_reactions"], "manual")
        self.assertEqual(self._play(1, human_reactions="auto")["initial_state"]["combatants"]["pc-talia"]
                         ["reaction_policy"], "auto")

    def test_no_shield_is_cast_for_a_human_who_did_not_opt_in(self) -> None:
        seeds = range(1, 9)
        off = sum(_shields_by(self._play(s), "pc-talia") for s in seeds)
        on = sum(_shields_by(self._play(s, human_reactions="auto"), "pc-talia") for s in seeds)
        self.assertEqual(off, 0)
        self.assertGreater(on, 0, "opting in restores the automatic Shield")

    def test_session_traces_replay(self) -> None:
        for kw in ({}, {"human_reactions": "conserve"}):
            t = self._play(2, **kw)
            rep = replay_match(t, self.rules)
            self.assertTrue(rep["deterministic_match"], rep.get("diffs"))

    def test_bad_value_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            self._play(1, human_reactions="sometimes")

    def test_hud_shows_the_policy(self) -> None:
        shown: list[str] = []
        run_interactive_session("goblin-ambush", rules=self.rules, play_as="pc-talia", input_fn=lambda _p: "e",
                                output_fn=shown.append, seed=3, max_rounds=3)  # she stands on a turn of hers
        self.assertTrue(any("Reactions: manual" in str(line) for line in shown))

    def test_cli_flag(self) -> None:
        args = build_arena_parser().parse_args(["play", "goblin-ambush", "--human-reactions", "conserve"])
        self.assertEqual(args.human_reactions, "conserve")
        self.assertEqual(build_arena_parser().parse_args(["play", "goblin-ambush"]).human_reactions, "manual")


if __name__ == "__main__":
    unittest.main()
