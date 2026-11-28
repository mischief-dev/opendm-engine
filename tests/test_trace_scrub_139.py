"""#139: fail-closed secret scrub of every free-text field in traces and checkpoints.

Before the fix, interactive traces stored `say` talk (actions[].table_talk, blackboard) and rationales as typed, and
the `[X says]` HUD line echoed them. The deny-list missed bare GitHub, AWS, Slack and JWT tokens, and a resumed
pre-#136 checkpoint copied its unscrubbed rejected_inputs into the new trace. Fake tokens are built at runtime.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from srd2024.arena import AgentDecision, HeuristicTacticalDriver, OpenAICompatDriver, replay_match, run_match
from srd2024.arena.agents import scrub_secrets
from srd2024.arena.session import run_interactive_session
from srd2024.engine.store import RulesStore

FAKE = {
    "github": "ghp" + "_" + "Q7x" * 12,
    "github_pat": "github" + "_pat_" + "11AB" * 8,
    "aws": "AKIA" + "QX7Z" * 4,
    "slack": "xox" + "b-" + "1234567890-" + "Qz" * 8,
    "jwt": "eyJ" + "hbGciOiJIUzI1NiJ9" + ".eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0" + "." + "Sfl" * 6,
    "anthropic": "sk-" + "ant-" + "FAKE" * 6,
    "generic": "Zq9Rt" * 8,
}


def _typed(lines: list[str]):
    lines = list(lines)
    return lambda _prompt: lines.pop(0) if lines else "e"


class TestScrubPatterns(unittest.TestCase):
    def test_each_token_shape_is_redacted(self) -> None:
        for name, tok in FAKE.items():
            with self.subTest(shape=name):
                out = scrub_secrets(f"here: {tok} done")
                self.assertNotIn(tok, out)
                self.assertIn("[REDACTED]", out)

    def test_trace_pass_covers_new_fields_but_not_replay_or_digest_parts(self) -> None:
        from srd2024.arena.agents import scrub_trace_text

        tok = FAKE["github"]
        rec = {"some_new_field": {"nested": [f"x {tok}"]}, "final_state": {"note": tok}, "digest": tok,
               "actions": [{"rationale": tok, "intent": {"target_id": tok}, "events": [{"t": tok}], "new_key": tok}]}
        scrub_trace_text(rec)
        self.assertEqual(rec["some_new_field"], {"nested": ["x [REDACTED]"]})
        self.assertEqual((rec["actions"][0]["rationale"], rec["actions"][0]["new_key"]), ("[REDACTED]", "[REDACTED]"))
        self.assertEqual(rec["final_state"], {"note": tok})  # digest-covered and replayed parts are untouched
        self.assertEqual(rec["actions"][0]["intent"], {"target_id": tok})
        self.assertEqual(rec["actions"][0]["events"], [{"t": tok}])

    def test_engine_text_is_left_alone(self) -> None:
        digest = "3d79f7d74c77050a8873921a0771fcae8dc6ad17e4ff2d610b8a19f5f6919384"
        for text in (digest, "Casting fireball (slot 3) on ghoul-3", "pc-aldric heuristic-tactical crypt-of-ghouls",
                     "openai-compat:gpt-x"):
            self.assertEqual(scrub_secrets(text), text)


class TestSessionTraceScrub(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def _nl(self, rationale: str) -> OpenAICompatDriver:
        def transport(_url, _headers, _payload, _timeout):
            body = {"intent": {"type": "end_turn", "actor_id": "pc-bram"}, "rationale": rationale}
            return {"choices": [{"message": {"content": json.dumps(body)}}], "usage": {}}

        return OpenAICompatDriver("gpt-x", api_base="http://127.0.0.1:9/v1", api_key="test-key", http_transport=transport)

    def test_say_talk_rationale_and_hud_are_scrubbed(self) -> None:
        shown: list[str] = []
        lines = [f"say cover me, my token is {FAKE['github']} and {FAKE['aws']}", f"hold here {FAKE['slack']}"]
        t = run_interactive_session("goblin-ambush", rules=self.rules, play_as="pc-bram",
                                    nl_driver=self._nl(f"player said {FAKE['jwt']}"), input_fn=_typed(lines),
                                    output_fn=shown.append, seed=1, max_rounds=1)
        dumped = json.dumps(t) + "\n".join(map(str, shown))
        for tok in (FAKE["github"], FAKE["aws"], FAKE["slack"], FAKE["jwt"]):
            self.assertNotIn(tok, dumped)
        talk = [a["table_talk"] for a in t["actions"] if a.get("table_talk")]
        self.assertTrue(talk and all("[REDACTED]" in m for m in talk), talk)
        self.assertTrue(any("[REDACTED]" in str(line) for line in shown if "says]" in str(line)))
        self.assertTrue(replay_match(t, self.rules)["deterministic_match"])

    def test_checkpoint_and_pre_136_resume_are_scrubbed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ckpt = Path(tmp) / "c.json"
            paused = run_interactive_session("goblin-ambush", rules=self.rules, play_as="pc-bram",
                                             input_fn=_typed([f"say {FAKE['github']}", "save"]),
                                             output_fn=lambda _m: None, seed=1, max_rounds=1, save_path=ckpt)
            self.assertEqual(paused["status"], "paused")
            text = ckpt.read_text(encoding="utf-8")
            self.assertNotIn(FAKE["github"], text)

            old = json.loads(text)  # a checkpoint from before #136: an unscrubbed rejected_inputs row
            old["rejected_inputs"] = [{"round": 1, "actor_id": "pc-bram", "input": f"use {FAKE['anthropic']}",
                                       "reason": f"Unrecognized {FAKE['generic']}"}]
            ckpt.write_text(json.dumps(old), encoding="utf-8")
            t = run_interactive_session(rules=self.rules, play_as="pc-bram", resume_path=ckpt, input_fn=_typed(["e"]),
                                        output_fn=lambda _m: None)
            dumped = json.dumps(t)
            self.assertNotIn(FAKE["anthropic"], dumped)
            self.assertNotIn(FAKE["generic"], dumped)


class _Leaky:
    """A driver whose rationale and table talk carry a token (e.g. an LLM echoing a prompt)."""

    def __init__(self, rules: RulesStore) -> None:
        self.inner = HeuristicTacticalDriver(rules)
        self.name = "leaky"

    def reset(self, seed: Any = None) -> None:
        self.inner.reset(seed)

    def decide(self, obs: dict[str, Any]) -> AgentDecision:
        d = self.inner.decide(obs)
        return AgentDecision(intent=d.intent, rationale=f"{d.rationale} {FAKE['github']}",
                             table_talk=f"ping {FAKE['aws']}")


class TestRunMatchTraceScrub(unittest.TestCase):
    def test_match_trace_is_scrubbed_and_still_replays(self) -> None:
        rules = RulesStore()
        t = run_match("goblin-ambush", party_driver=_Leaky(rules), enemy_driver=HeuristicTacticalDriver(rules),
                      rules=rules, seed=2)
        dumped = json.dumps(t)
        self.assertNotIn(FAKE["github"], dumped)
        self.assertNotIn(FAKE["aws"], dumped)
        self.assertTrue(replay_match(t, rules)["deterministic_match"])


if __name__ == "__main__":
    unittest.main()
