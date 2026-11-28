"""#117: move segments don't use up max_actions_per_turn (trace config `action_cap_counts_moves: false`).

In Patrick's Ashfall Keep run, Aldric moved twice, swung twice (Extra Attack), used Action Surge and swung once, and
the 6-intent cap ended his turn before the Surge's second attack. New traces record `action_cap_counts_moves: false`:
moves are bounded by MAX_MOVE_SEGMENTS_PER_TURN (12) instead of the cap. A trace without the key replays with the
old rule, so every committed trace replays unchanged.
"""

from __future__ import annotations

import copy
import unittest
from typing import Any

from srd2024.arena import AgentDecision, HeuristicTacticalDriver, replay_match, run_match
from srd2024.arena.runner import MAX_MOVE_SEGMENTS_PER_TURN
from srd2024.arena.scenarios import _SPEC_ALDRIC_L5
from srd2024.engine.store import RulesStore


def _scenario(enemy: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "cap-117", "name": "Action cap", "description": "Custom: #117 action cap.", "tier": 2,
        "party_level": 5, "max_rounds": 2,
        "party": [{"id": "pc-aldric", "spec": copy.deepcopy(_SPEC_ALDRIC_L5), "position": {"x": 0, "y": 0}}],
        "enemies": [enemy],
    }


_OGRE = {"id": "ogre-1", "monster": "ogre", "name": "Ogre", "position": {"x": 35, "y": 0}}


class _Script:
    """Plays a fixed list of intents on the scripted actor's first turn, then ends every turn."""

    name = "script"

    def __init__(self, actor: str, plan: list[dict[str, Any]]) -> None:
        self.actor, self.plan, self.done = actor, plan, False

    def reset(self, seed: Any = None) -> None:
        return None

    def decide(self, obs: dict[str, Any]) -> AgentDecision:
        me = obs["self"]["id"]
        if me == self.actor and not self.done and self.plan:
            intent = self.plan.pop(0)
            if not self.plan:
                self.done = True
            return AgentDecision(intent={**intent, "actor_id": me}, rationale="scripted")
        self.done = self.done or me == self.actor
        return AgentDecision(intent={"type": "end_turn", "actor_id": me}, rationale="done")


def _aldric_plan() -> list[dict[str, Any]]:
    swing = {"type": "attack", "target_id": "ogre-1", "weapon": "longsword"}
    return [{"type": "move", "to": {"x": 15, "y": 0}}, {"type": "move", "to": {"x": 30, "y": 0}}, dict(swing),
            dict(swing), {"type": "class_feature", "feature": "action_surge"}, dict(swing), dict(swing)]


class TestActionCapMoves(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()
        # A seed where Aldric acts first, so the scripted path is open.
        for seed in range(1, 60):
            t = run_match(_scenario(_OGRE), party_driver=HeuristicTacticalDriver(cls.rules),
                          enemy_driver=HeuristicTacticalDriver(cls.rules), rules=cls.rules, seed=seed, max_rounds=1)
            if t["initial_state"]["turn_order"][0] == "pc-aldric":
                cls.seed = seed
                break

    def _aldric_turn(self, **kw: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        r = self.rules
        t = run_match(_scenario(_OGRE), party_driver=_Script("pc-aldric", _aldric_plan()),
                      enemy_driver=HeuristicTacticalDriver(r), rules=r, seed=self.seed, max_rounds=1, **kw)
        first = [a for a in t["actions"] if a["actor_id"] == "pc-aldric" and a["turn_index"] == 0]
        return t, first

    def test_extra_attack_plus_action_surge_fit_in_the_default_cap(self) -> None:
        t, turn = self._aldric_turn()
        self.assertIs(t["config"]["action_cap_counts_moves"], False)
        kinds = [a["intent"]["type"] for a in turn]
        self.assertEqual(kinds, ["move", "move", "attack", "attack", "class_feature", "attack", "attack", "end_turn"])
        self.assertTrue(all(a["first_attempt_legal"] for a in turn), [a.get("rationale") for a in turn])
        self.assertTrue(replay_match(t, self.rules)["deterministic_match"])

    def test_old_rule_still_cuts_the_surge_attack_and_old_traces_replay(self) -> None:
        t, turn = self._aldric_turn(action_cap_counts_moves=True)
        kinds = [a["intent"]["type"] for a in turn]
        self.assertEqual(kinds, ["move", "move", "attack", "attack", "class_feature", "attack", "end_turn"])
        self.assertTrue(turn[-1]["auto_end_turn"])
        old = copy.deepcopy(t)
        del old["config"]["action_cap_counts_moves"]  # a trace recorded before #117
        rep = replay_match(old, self.rules)
        self.assertTrue(rep["deterministic_match"], rep.get("diffs"))

    def test_interactive_session_uses_the_same_rule(self) -> None:
        from srd2024.arena.session import run_interactive_session

        t = run_interactive_session(_scenario(_OGRE), rules=self.rules,
                                    seat_overrides={"pc-aldric": _Script("pc-aldric", _aldric_plan())},
                                    input_fn=lambda _p: "e", output_fn=lambda _m: None, seed=self.seed, max_rounds=1)
        self.assertIs(t["config"]["action_cap_counts_moves"], False)
        turn = [a["intent"]["type"] for a in t["actions"] if a["actor_id"] == "pc-aldric" and a["turn_index"] == 0]
        self.assertEqual(turn, ["move", "move", "attack", "attack", "class_feature", "attack", "attack", "end_turn"])
        self.assertTrue(replay_match(t, self.rules)["deterministic_match"])

    def test_a_looping_mover_stops_at_the_move_bound(self) -> None:
        self.assertEqual(MAX_MOVE_SEGMENTS_PER_TURN, 12)
        horse = {"id": "horse-1", "monster": "warhorse", "name": "Warhorse", "position": {"x": 200, "y": 30}}
        shuffle = [{"type": "dash"}] + [{"type": "move", "to": {"x": 200 + 5 * (i % 2 == 0), "y": 30}}
                                        for i in range(30)]
        r = self.rules
        t = run_match(_scenario(horse), party_driver=HeuristicTacticalDriver(r),
                      enemy_driver=_Script("horse-1", shuffle), rules=r, seed=1, max_rounds=1)
        turn = [a for a in t["actions"] if a["actor_id"] == "horse-1"]
        moves = [a for a in turn if a["intent"]["type"] == "move" and not a["forced_fallback"]]
        self.assertEqual(len(moves), MAX_MOVE_SEGMENTS_PER_TURN)
        self.assertTrue(turn[-1]["auto_end_turn"])
        self.assertIn("move segments", turn[-1]["rationale"])
        self.assertTrue(replay_match(t, r)["deterministic_match"])


if __name__ == "__main__":
    unittest.main()
