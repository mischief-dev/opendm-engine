"""#26: natural-language turns record what the player typed (`player_input`) and the translator (`nl_driver`).

Before this, a `play --nl-driver` transcript kept the model's intent and rationale but not the player's words, so a
translation couldn't be checked afterwards. Replay ignores the new keys, so digests and determinism don't change.
"""

from __future__ import annotations

import json
import unittest
from typing import Any

from srd2024.arena import OpenAICompatDriver, replay_match
from srd2024.arena.session import run_interactive_session
from srd2024.engine.store import RulesStore


def _nl(replies: list[dict[str, Any]]) -> OpenAICompatDriver:
    def transport(_url, _headers, _payload, _timeout):
        return {"choices": [{"message": {"content": json.dumps(replies.pop(0))}}], "usage": {"prompt_tokens": 5}}

    return OpenAICompatDriver("gpt-x", api_base="http://127.0.0.1:9/v1", api_key="test-key", http_transport=transport)


def _typed(lines: list[str]):
    lines = list(lines)
    return lambda _prompt: lines.pop(0) if lines else "e"


class TestTracePlayerInput(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def _play(self, nl, lines, **kw) -> dict[str, Any]:
        return run_interactive_session("goblin-ambush", rules=self.rules, play_as="pc-bram", nl_driver=nl,
                                       input_fn=_typed(lines), output_fn=lambda _m: None, seed=1, max_rounds=1, **kw)

    def test_accepted_nl_action_keeps_the_typed_text(self) -> None:
        nl = _nl([{"intent": {"type": "end_turn", "actor_id": "pc-bram"}, "rationale": "player holds"}])
        t = self._play(nl, ["Hold here, I'm done for now."])
        mine = [a for a in t["actions"] if a.get("player_input") is not None]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["actor_id"], "pc-bram")
        self.assertEqual(mine[0]["player_input"], "Hold here, I'm done for now.")
        self.assertEqual(mine[0]["nl_driver"], "openai-compat:gpt-x")
        self.assertEqual(mine[0]["rationale"], "player holds")
        others = [a for a in t["actions"] if a is not mine[0]]
        self.assertTrue(others)
        self.assertTrue(all("player_input" not in a and "nl_driver" not in a for a in others))

        replay = replay_match(t, self.rules)
        self.assertTrue(replay["deterministic_match"], replay)

    def test_engine_rejected_nl_intent_keeps_the_text_on_the_violation(self) -> None:
        nl = _nl([{"intent": {"type": "attack", "actor_id": "pc-bram", "target_id": "nobody", "weapon": "longsword"},
                   "rationale": "attack the ghost"}])
        t = self._play(nl, ["Got him!", "e"], max_retries_per_action=1)
        viol = [v for v in t["violations"] if v.get("player_input") is not None]
        self.assertEqual(len(viol), 1)
        self.assertEqual((viol[0]["player_input"], viol[0]["nl_driver"]), ("Got him!", "openai-compat:gpt-x"))
        self.assertEqual(viol[0]["intent"]["target_id"], "nobody")

    def test_no_action_nl_reply_keeps_text_and_translator_in_rejected_inputs(self) -> None:
        nl = _nl([{"intent": None, "clarify": "Block whom? Name an ally."}])
        t = self._play(nl, ["block for my friend", "e"])
        rej = [r for r in t["rejected_inputs"] if r["input"] == "block for my friend"]
        self.assertEqual(len(rej), 1)
        self.assertEqual(rej[0]["nl_driver"], "openai-compat:gpt-x")
        self.assertIn("Block whom?", rej[0]["reason"])
        cli = [r for r in t["rejected_inputs"] if r["input"] != "block for my friend"]
        self.assertTrue(all("nl_driver" not in r for r in cli))

    def test_menu_and_cli_turns_get_no_new_keys(self) -> None:
        t = run_interactive_session("goblin-ambush", rules=self.rules, play_as="pc-bram", input_fn=_typed(["e"]),
                                    output_fn=lambda _m: None, seed=1, max_rounds=1)
        self.assertTrue(all("player_input" not in a for a in t["actions"]))
        self.assertTrue(all("player_input" not in v for v in t["violations"]))


if __name__ == "__main__":
    unittest.main()
