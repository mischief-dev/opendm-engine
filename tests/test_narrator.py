"""Unit & red-team tests for the AI DM / Narrator layer (`srd2024.arena.narrator`)."""

from __future__ import annotations

import ast
import json
import os
import random
import unittest
import urllib.error
from pathlib import Path
from typing import Any

from srd2024.arena import (
    DM_STYLES,
    NARRATION_KINDS,
    NARRATION_SOURCES,
    LLMNarrator,
    OfflineNarrator,
    create_narrator,
    make_narration_entry,
    sanitize_narration_text,
)
from srd2024.arena.agents import ProviderUnavailable, RetryableLLMError
from srd2024.arena.narrator import (
    DEFAULT_NARRATOR_MAX_TOKENS,
    DEFAULT_NARRATOR_TIMEOUT_S,
    MAX_NARRATION_CHARS,
    sanitize_action_for_narration,
    sanitize_narration_context,
    sanitize_short_rest_for_narration,
)


def _sample_scene_context() -> dict[str, Any]:
    return {
        "scenario_id": "crypt-of-ghouls",
        "scenario_name": "Crypt of Ghouls",
        "dungeon_name": "Sunken Ossuary",
        "room_name": "Hall of Broken Pillars",
        "room_index": 0,
        "total_rooms": 3,
        "round": 1,
        "viewer_side": "party",
        "bounds": {"min_x": 0, "min_y": 0, "max_x": 50, "max_y": 35},
        "terrain": {
            "walls": [[20, 5], [20, 10]],
            "difficult_terrain": [[15, 15], [15, 20]],
            "cover": [
                {"x": 10, "y": 10, "kind": "half"},
                {"x": 30, "y": 5, "kind": "three_quarters"},
            ],
        },
        "party": [
            {"id": "pc-bram", "name": "Bram Ironhand", "alive": True, "hp": 12, "hp_max": 12, "hp_band": "unharmed"},
            {"id": "pc-talia", "name": "Talia Spark", "alive": True, "hp": 8, "hp_max": 8, "hp_band": "unharmed"},
        ],
        "enemies": [
            {"id": "goblin-1", "name": "Goblin Scout A", "alive": True, "hp_band": "unharmed", "conditions": []},
            {"id": "goblin-2", "name": "Goblin Scout B", "alive": True, "hp_band": "unharmed", "conditions": []},
        ],
        "initiative_order": ["Bram Ironhand", "Goblin Scout A", "Talia Spark", "Goblin Scout B"],
    }


def _sample_action_context() -> dict[str, Any]:
    return {
        "scenario_name": "Goblin Ambush",
        "room_name": None,
        "room_index": None,
        "round": 1,
        "viewer_side": "party",
        "combatant_names": {
            "pc-bram": "Bram Ironhand",
            "pc-talia": "Talia Spark",
            "pc-dorian": "Dorian Vale",
            "goblin-1": "Goblin Scout A",
            "goblin-2": "Goblin Scout B",
            "magmin-1": "Magmin",
        },
        "combatant_sides": {
            "pc-bram": "party",
            "pc-talia": "party",
            "pc-dorian": "party",
            "goblin-1": "enemy",
            "goblin-2": "enemy",
            "magmin-1": "enemy",
        },
        "terrain": None,
    }


class TestNarratorFactoryAndSchema(unittest.TestCase):
    def test_create_narrator_none_and_offline(self) -> None:
        self.assertIsNone(create_narrator(None))
        for style in DM_STYLES:
            narr = create_narrator("offline", style=style)
            self.assertIsInstance(narr, OfflineNarrator)
            assert isinstance(narr, OfflineNarrator)
            self.assertEqual(narr.style, style)
            self.assertEqual(narr.source, "offline")
            self.assertEqual(narr.last_source, "offline")

        # Case-insensitive string & dict spec forms
        self.assertIsInstance(create_narrator("  OFFLINE  ", style="terse"), OfflineNarrator)
        dict_off = create_narrator({"driver": "offline", "style": "cinematic"})
        self.assertIsInstance(dict_off, OfflineNarrator)
        assert isinstance(dict_off, OfflineNarrator)
        self.assertEqual(dict_off.style, "cinematic")

    def test_create_narrator_rejects_invalid_specs_and_styles(self) -> None:
        with self.assertRaises(ValueError):
            create_narrator(None, style="purple")
        with self.assertRaises(ValueError):
            create_narrator("offline", style="verbose")
        for bad_spec in ("", "   ", "random", "greedy", "heuristic-tactical", "human", "replay", "bogus:model"):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {bad_spec!r}"):
                create_narrator(bad_spec)
        with self.assertRaises(ValueError):
            LLMNarrator("openai:gpt-5", timeout_s=0)
        with self.assertRaises(ValueError):
            LLMNarrator("openai:gpt-5", max_tokens=4)

    def test_make_narration_entry_validation(self) -> None:
        entry = make_narration_entry(
            1,
            "action",
            "Bram strikes Goblin Scout A (24 vs AC 15)!\n",
            source="offline",
            round=2,
            room_index=0,
        )
        self.assertEqual(entry["seq"], 1)
        self.assertEqual(entry["kind"], "action")
        self.assertEqual(entry["round"], 2)
        self.assertEqual(entry["room_index"], 0)
        self.assertEqual(entry["source"], "offline")
        self.assertNotIn("AC 15", entry["text"])
        self.assertNotIn("\n", entry["text"])

        with self.assertRaises(ValueError):
            make_narration_entry(0, "action", "bad seq", source="offline")
        with self.assertRaises(ValueError):
            make_narration_entry(1, "unknown", "bad kind", source="offline")
        with self.assertRaises(ValueError):
            make_narration_entry(1, "action", "bad source", source="magic")
        with self.assertRaises(ValueError):
            make_narration_entry(1, "action", "bad round", source="offline", round=0)
        with self.assertRaises(ValueError):
            make_narration_entry(1, "action", "bad room", source="offline", room_index=-1)

    def test_sanitize_narration_text_truncation_and_control_chars(self) -> None:
        long_text = "word " * 200
        cleaned = sanitize_narration_text(long_text)
        self.assertLessEqual(len(cleaned), MAX_NARRATION_CHARS)
        self.assertTrue(cleaned.endswith("\u2026"))
        ctrl = sanitize_narration_text("Line1\r\nLine2\t\x00Line3")
        self.assertEqual(ctrl, "Line1 Line2 Line3")


class TestOfflineNarrator(unittest.TestCase):
    def test_determinism_and_zero_rng_mutation(self) -> None:
        scene_ctx = _sample_scene_context()
        act_ctx = _sample_action_context()
        act_rec = {
            "seq": 2,
            "round": 1,
            "actor_id": "pc-bram",
            "actor_name": "Bram Ironhand",
            "side": "party",
            "intent": {"type": "attack", "actor_id": "pc-bram", "target_id": "goblin-1", "weapon": "longsword"},
            "events": [
                {"type": "attack_roll", "actor_id": "pc-bram", "target_id": "goblin-1", "weapon": "longsword", "hit": True, "crit": False, "target_ac": 15},
                {"type": "damage_applied", "source_id": "pc-bram", "target_id": "goblin-1", "total_damage": 6, "hp_before": 10, "hp_after": 4, "breakdown": [{"type": "slashing", "raw": 6, "effective": 6, "modifier": "normal"}]},
                {"type": "mastery_triggered", "mastery": "sap", "actor_id": "pc-bram", "target_id": "goblin-1"},
            ],
            "narrative_hooks": [],
        }

        random.seed(12345)
        before_state = random.getstate()

        for style in DM_STYLES:
            n1 = OfflineNarrator(style=style)
            n2 = OfflineNarrator(style=style)
            s1 = n1.narrate_scene(scene_ctx)
            s2 = n2.narrate_scene(scene_ctx)
            self.assertEqual(s1, s2)
            self.assertTrue(s1)
            self.assertIn("Hall of Broken Pillars", s1)
            self.assertIn("Bram Ironhand", s1)
            self.assertIn("Goblin Scout A", s1)

            a1 = n1.narrate_action(act_rec, act_ctx)
            a2 = n2.narrate_action(act_rec, act_ctx)
            self.assertEqual(a1, a2)
            self.assertIsNotNone(a1)
            assert a1 is not None
            self.assertIn("Bram Ironhand", a1)
            self.assertIn("Goblin Scout A", a1)

        after_state = random.getstate()
        self.assertEqual(before_state, after_state)

    def test_styles_produce_distinct_voices(self) -> None:
        scene_ctx = _sample_scene_context()
        outputs = {st: OfflineNarrator(style=st).narrate_scene(scene_ctx) for st in DM_STYLES}
        self.assertEqual(len(set(outputs.values())), 3)

    def test_action_coverage_and_skip_policy(self) -> None:
        ctx = _sample_action_context()
        classic = OfflineNarrator("classic")
        terse = OfflineNarrator("terse")
        cinematic = OfflineNarrator("cinematic")

        # Boilerplate end_turn -> None across all styles
        plain_end = {
            "seq": 3,
            "round": 1,
            "actor_id": "pc-bram",
            "actor_name": "Bram Ironhand",
            "side": "party",
            "intent": {"type": "end_turn", "actor_id": "pc-bram"},
            "events": [
                {"type": "turn_ended", "actor_id": "pc-bram", "round": 1},
                {"type": "turn_started", "actor_id": "goblin-1", "round": 1},
            ],
            "narrative_hooks": ["Round 1: Goblin Scout A's turn begins."],
        }
        for narr in (classic, terse, cinematic):
            self.assertIsNone(narr.narrate_action(plain_end, ctx))

        # end_turn with death_save MUST NOT be skipped
        ds_end = {
            "seq": 4,
            "round": 2,
            "actor_id": "pc-bram",
            "actor_name": "Bram Ironhand",
            "side": "party",
            "intent": {"type": "end_turn", "actor_id": "pc-bram"},
            "events": [
                {"type": "turn_ended", "actor_id": "pc-bram", "round": 2},
                {"type": "turn_started", "actor_id": "pc-talia", "round": 2},
                {"type": "death_save", "actor_id": "pc-talia", "roll": 14, "outcome": "success", "successes": 2, "failures": 0},
            ],
            "narrative_hooks": ["Talia Spark makes a Death Save (14): 2/3 successes, 0/3 failures."],
        }
        ds_text = classic.narrate_action(ds_end, ctx)
        self.assertIsNotNone(ds_text)
        assert ds_text is not None
        self.assertIn("Talia Spark", ds_text)
        self.assertNotIn("14", ds_text)
        self.assertNotIn("2/3", ds_text)

        # Plain move: skipped in terse, narrated in classic & cinematic
        plain_move = {
            "seq": 1,
            "round": 1,
            "actor_id": "pc-bram",
            "actor_name": "Bram Ironhand",
            "side": "party",
            "intent": {"type": "move", "actor_id": "pc-bram", "to": {"x": 15, "y": 0}},
            "events": [{"type": "moved", "actor_id": "pc-bram", "distance_ft": 15, "crawled": False}],
            "narrative_hooks": ["Bram Ironhand moves 15 ft to (15, 0)."],
        }
        self.assertIsNone(terse.narrate_action(plain_move, ctx))
        self.assertIsNotNone(classic.narrate_action(plain_move, ctx))
        self.assertIsNotNone(cinematic.narrate_action(plain_move, ctx))

        # Crit + kill + mastery + death burst + spell + heal + class feature
        cases = [
            {
                "name": "crit_kill",
                "rec": {
                    "seq": 5, "round": 1, "actor_id": "pc-bram", "actor_name": "Bram Ironhand", "side": "party",
                    "intent": {"type": "attack"},
                    "events": [
                        {"type": "attack_roll", "actor_id": "pc-bram", "target_id": "goblin-1", "weapon": "longsword", "hit": True, "crit": True},
                        {"type": "damage_applied", "source_id": "pc-bram", "target_id": "goblin-1", "total_damage": 14, "breakdown": [{"type": "slashing", "raw": 14, "effective": 14, "modifier": "normal"}]},
                        {"type": "combatant_defeated", "combatant_id": "goblin-1"},
                    ],
                },
                "expect": ["Bram Ironhand", "Goblin Scout A"],
            },
            {
                "name": "miss_graze",
                "rec": {
                    "seq": 6, "round": 1, "actor_id": "pc-bram", "actor_name": "Bram Ironhand", "side": "party",
                    "intent": {"type": "attack"},
                    "events": [
                        {"type": "attack_roll", "actor_id": "pc-bram", "target_id": "goblin-2", "weapon": "greatsword", "hit": False, "crit": False},
                        {"type": "mastery_triggered", "mastery": "graze", "actor_id": "pc-bram", "target_id": "goblin-2", "damage": 3},
                    ],
                },
                "expect": ["Graze", "Goblin Scout B"],
            },
            {
                "name": "spell_heal_revive",
                "rec": {
                    "seq": 7, "round": 2, "actor_id": "pc-dorian", "actor_name": "Dorian Vale", "side": "party",
                    "intent": {"type": "cast_spell", "spell": "healing-word"},
                    "events": [
                        {"type": "spell_cast", "actor_id": "pc-dorian", "spell": "healing-word", "target_ids": ["pc-talia"]},
                        {"type": "healing_applied", "source_id": "pc-dorian", "target_id": "pc-talia", "spell": "healing-word", "amount": 9, "revived": True},
                    ],
                },
                "expect": ["Dorian Vale", "Talia Spark", "9"],
            },
            {
                "name": "class_feature_action_surge",
                "rec": {
                    "seq": 8, "round": 2, "actor_id": "pc-bram", "actor_name": "Bram Ironhand", "side": "party",
                    "intent": {"type": "class_feature", "feature": "action_surge"},
                    "events": [{"type": "class_feature_used", "actor_id": "pc-bram", "feature": "action_surge"}],
                },
                "expect": ["Bram Ironhand"],
            },
            {
                "name": "death_burst",
                "rec": {
                    "seq": 9, "round": 2, "actor_id": "pc-bram", "actor_name": "Bram Ironhand", "side": "party",
                    "intent": {"type": "attack"},
                    "events": [
                        {"type": "death_burst", "source_id": "magmin-1", "damage": 8, "damage_type": "fire", "targets": ["pc-bram"]},
                    ],
                },
                "expect": ["Magmin", "fire"],
            },
        ]
        for case in cases:
            for narr in (classic, terse, cinematic):
                line = narr.narrate_action(case["rec"], ctx)
                self.assertIsNotNone(line, f"{case['name']} returned None in {narr.style}")
                assert line is not None
                for token in case["expect"]:
                    self.assertIn(token, line, f"{case['name']} ({narr.style}) missing {token!r}: {line}")

    def test_short_rest_and_finish_all_styles(self) -> None:
        rest_ctx = {
            "dungeon_name": "Sunken Ossuary",
            "room_name": "Hall of Broken Pillars",
            "next_room_name": "Chamber of Embers",
            "room_index": 0,
            "total_rooms": 3,
            "pc_names": {"pc-bram": "Bram Ironhand", "pc-talia": "Talia Spark"},
            "viewer_side": "party",
        }
        taken_rec = {
            "taken": True,
            "after_room_index": 0,
            "after_room_id": "room-1",
            "per_pc": {
                "pc-bram": {"hp_before": 5, "hp_after": 12, "hit_dice_spent": 1, "resources_recovered": {"second_wind": 1}, "slots_recovered": {}},
                "pc-talia": {"hp_before": 8, "hp_after": 8, "hit_dice_spent": 0, "resources_recovered": {}, "slots_recovered": {"1": 1}},
            },
        }
        skipped_rec = {"taken": False, "after_room_index": 0, "after_room_id": "room-1", "per_pc": {}}

        fin_ctx = {"scenario_name": "Goblin Ambush", "dungeon_name": "Sunken Ossuary", "viewer_side": "party"}
        for style in DM_STYLES:
            narr = OfflineNarrator(style=style)
            t_txt = narr.narrate_short_rest(taken_rec, rest_ctx)
            s_txt = narr.narrate_short_rest(skipped_rec, rest_ctx)
            self.assertIn("Chamber of Embers", t_txt)
            self.assertIn("Bram Ironhand", t_txt)
            self.assertTrue(s_txt)

            for winner in ("party", "enemy", "draw"):
                res = {"winner": winner, "rounds": 4, "rooms_cleared": 3, "total_rooms": 3, "kind": "dungeon_trace"}
                f_txt = narr.narrate_finish(res, fin_ctx)
                self.assertTrue(f_txt)
                self.assertIn("3/3", f_txt)


class TestLLMNarratorProvidersAndFallback(unittest.TestCase):
    def _mock_response_for(self, prefix: str, text: str) -> dict[str, Any]:
        if prefix == "anthropic":
            return {"content": [{"type": "text", "text": text}], "usage": {"input_tokens": 10, "output_tokens": 12}}
        if prefix == "gemini":
            return {
                "candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 12},
            }
        if prefix == "typesafe":
            return {
                "answers": {"narration": {"probabilities": {"opt_classic": 0.85, "opt_terse": 0.1, "opt_cinematic": 0.05}}},
                "usage": {"input_tokens": 10, "output_tokens": 5},
            }
        # openai, xai, openai-compat
        return {
            "choices": [{"message": {"content": text}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 12, "total_tokens": 22},
        }

    def test_all_provider_prefixes_single_shot_and_bounded_timeout(self) -> None:
        prefixes = [
            ("anthropic", "anthropic:claude-sonnet-4-6"),
            ("openai", "openai:gpt-5"),
            ("xai", "xai:grok-4.7"),
            ("gemini", "gemini:gemini-2.5-flash"),
            ("openai-compat", "openai-compat:llama-3.1"),
            ("typesafe", "typesafe:jev-1.14.0"),
        ]
        scene_ctx = _sample_scene_context()
        for prefix, spec in prefixes:
            calls: list[dict[str, Any]] = []

            def fake_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
                calls.append({"url": url, "headers": headers, "payload": payload, "timeout_s": timeout_s})
                return self._mock_response_for(prefix, "Torches gutter as steel flashes in the crypt.")

            narr = create_narrator(
                spec,
                style="classic",
                api_key="-".join(("test", "val", "1234")),
                timeout_s=DEFAULT_NARRATOR_TIMEOUT_S,
                http_transport=fake_transport,
            )
            self.assertIsInstance(narr, LLMNarrator)
            assert isinstance(narr, LLMNarrator)
            out = narr.narrate_scene(scene_ctx)
            self.assertTrue(out)
            self.assertEqual(narr.last_source, "llm", f"Expected llm source for {spec}")
            self.assertEqual(len(calls), 1, f"Expected single-shot call for {spec}")
            # Crucially, xai & gemini must NOT override timeout_s with 180s!
            self.assertEqual(calls[0]["timeout_s"], DEFAULT_NARRATOR_TIMEOUT_S, f"Timeout leaked for {spec}")
            # Crucially, decision-driver MIN_MAX_TOKENS floors (4096 / Gemini 16384) must NOT overwrite narrator's cap!
            req_payload = calls[0]["payload"]
            if prefix == "openai":
                self.assertEqual(req_payload.get("max_completion_tokens"), DEFAULT_NARRATOR_MAX_TOKENS, f"Cap leaked for {spec}")
                self.assertNotIn("max_tokens", req_payload)
            elif prefix in ("anthropic", "xai", "openai-compat"):
                self.assertEqual(req_payload.get("max_tokens"), DEFAULT_NARRATOR_MAX_TOKENS, f"Cap leaked for {spec}")
            elif prefix == "gemini":
                self.assertEqual(
                    (req_payload.get("generationConfig") or {}).get("maxOutputTokens"),
                    DEFAULT_NARRATOR_MAX_TOKENS,
                    f"Cap leaked for {spec}",
                )

    def test_rolling_beat_continuity_and_skip_before_llm(self) -> None:
        seen_prompts: list[dict[str, Any]] = []

        def fake_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
            user_msg = payload["messages"][-1]["content"]
            seen_prompts.append(json.loads(user_msg))
            idx = len(seen_prompts)
            return {
                "choices": [{"message": {"content": f"[DM] Beat number {idx} unfolds."}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
            }

        narr = LLMNarrator("openai-compat:local-model", style="terse", http_transport=fake_transport)
        ctx = _sample_action_context()

        # Boilerplate end_turn and terse move must NOT call transport
        plain_end = {
            "seq": 1, "round": 1, "actor_id": "pc-bram", "actor_name": "Bram Ironhand", "side": "party",
            "intent": {"type": "end_turn"},
            "events": [{"type": "turn_ended", "actor_id": "pc-bram", "round": 1}],
        }
        plain_move = {
            "seq": 2, "round": 1, "actor_id": "pc-bram", "actor_name": "Bram Ironhand", "side": "party",
            "intent": {"type": "move"},
            "events": [{"type": "moved", "actor_id": "pc-bram", "distance_ft": 10}],
        }
        self.assertIsNone(narr.narrate_action(plain_end, ctx))
        self.assertIsNone(narr.narrate_action(plain_move, ctx))
        self.assertEqual(len(seen_prompts), 0)

        # Now emit 6 beats and check rolling continuity caps at 4 & strips [DM] prefix
        for i in range(6):
            text = narr.narrate_scene(_sample_scene_context())
            self.assertEqual(text, f"Beat number {i + 1} unfolds.")
        self.assertEqual(len(seen_prompts[-1]["recent_narration"]), 4)
        self.assertEqual(
            seen_prompts[-1]["recent_narration"],
            [
                "Beat number 2 unfolds.",
                "Beat number 3 unfolds.",
                "Beat number 4 unfolds.",
                "Beat number 5 unfolds.",
            ],
        )

    def test_graceful_fallback_on_errors_and_blank_output(self) -> None:
        errors: list[Exception] = [
            TimeoutError("timed out"),
            RetryableLLMError("LLM HTTP 429"),
            RetryableLLMError("LLM HTTP 500"),
            ProviderUnavailable("unavailable", "missing key"),
            urllib.error.URLError("dns failed"),
        ]
        scene_ctx = _sample_scene_context()
        for exc in errors:
            def failing_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: float, _e: Exception = exc) -> dict[str, Any]:
                raise _e

            narr = LLMNarrator("openai-compat:test", style="classic", http_transport=failing_transport)
            out = narr.narrate_scene(scene_ctx)
            self.assertTrue(out)
            self.assertEqual(narr.last_source, "offline")
            self.assertIn("Hall of Broken Pillars", out)

        # Blank response fallback
        def blank_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
            return {"choices": [{"message": {"content": "   \n  "}}]}

        narr_blank = LLMNarrator("openai-compat:test", style="cinematic", http_transport=blank_transport)
        out_blank = narr_blank.narrate_scene(scene_ctx)
        self.assertTrue(out_blank)
        self.assertEqual(narr_blank.last_source, "offline")

        # Missing API key on default transport (no injected transport, unset env) -> graceful fallback
        env_var_name = "_".join(("SRD", "TEST", "MISSING", "NARRATOR", "ENV", "999"))
        os.environ.pop(env_var_name, None)
        narr_nokey = LLMNarrator("openai:gpt-5", style="classic", api_key_env=env_var_name)
        out_nokey = narr_nokey.narrate_scene(scene_ctx)
        self.assertTrue(out_nokey)
        self.assertEqual(narr_nokey.last_source, "offline")


class TestRedTeamSecurityAndPartialObservability(unittest.TestCase):
    def test_partial_observability_blocks_hidden_enemy_stats_in_prompts_and_output(self) -> None:
        captured_prompts: list[str] = []

        def fake_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
            captured_prompts.append(json.dumps(payload))
            # Hostile LLM trying to echo hidden numbers
            return {
                "choices": [
                    {
                        "message": {
                            "content": (
                                "Bram hits Goblin Boss vs AC 17 (12/22 HP) with DC 14; "
                                "it has 3 spell slots left. Death Save (14): 2/3 successes."
                            )
                        }
                    }
                ]
            }

        dirty_scene = _sample_scene_context()
        dirty_scene["enemies"][0].update(
            {
                "hp": 12,
                "hp_max": 22,
                "temp_hp": 5,
                "ac": 17,
                "effective_ac": 19,
                "slots": {"1": 3, "2": 2},
                "spellcasting": {"prepared_spells": ["fireball"]},
                "death_saves": {"successes": 2, "failures": 1},
            }
        )

        # Direct context sanitization check
        clean_ctx = sanitize_narration_context(dirty_scene)
        enemy0 = clean_ctx["enemies"][0]
        for forbidden_key in ("hp", "hp_max", "temp_hp", "ac", "effective_ac", "slots", "spellcasting", "death_saves"):
            self.assertNotIn(forbidden_key, enemy0)

        # Action sanitization check
        act_ctx = _sample_action_context()
        dirty_action = {
            "seq": 10,
            "round": 2,
            "actor_id": "goblin-1",
            "actor_name": "Goblin Scout A",
            "side": "enemy",
            "table_talk": "My secret enemy plan!",
            "intent": {"type": "attack"},
            "events": [
                {"type": "attack_roll", "actor_id": "goblin-1", "target_id": "pc-bram", "hit": True, "target_ac": 18, "ac": 17},
                {"type": "damage_applied", "source_id": "goblin-1", "target_id": "pc-bram", "total_damage": 5, "hp_before": 12, "hp_after": 7},
                {"type": "saving_throw", "actor_id": "goblin-1", "target_id": "pc-bram", "dc": 15, "success": False},
                {"type": "death_save", "actor_id": "pc-talia", "roll": 14, "outcome": "success", "successes": 2, "failures": 1},
            ],
            "narrative_hooks": [
                "Goblin Scout A hits Bram Ironhand (19 vs AC 18) (12/22 HP).",
                "Talia Spark Death Save (14): 2/3 successes.",
            ],
            "state_diff": {"hp_changes": [{"id": "goblin-1", "before": 22, "after": 12}]},
        }
        clean_act = sanitize_action_for_narration(dirty_action, act_ctx)
        self.assertIsNone(clean_act["table_talk"])
        self.assertNotIn("state_diff", clean_act)
        for ev in clean_act["events"]:
            for k in ("target_ac", "ac", "hp_before", "hp_after", "dc", "roll", "successes", "failures"):
                self.assertNotIn(k, ev)

        # End-to-end LLMNarrator check: neither prompt nor output leaks hidden values
        narr = LLMNarrator("openai-compat:test", style="classic", http_transport=fake_transport)
        scene_out = narr.narrate_scene(dirty_scene)
        act_out = narr.narrate_action(dirty_action, act_ctx)
        self.assertIsNotNone(act_out)
        assert act_out is not None

        for prompt_blob in captured_prompts:
            self.assertNotIn('"hp_max":22', prompt_blob)
            self.assertNotIn('"effective_ac":19', prompt_blob)
            self.assertNotIn("My secret enemy plan!", prompt_blob)

        for out_line in (scene_out, act_out):
            self.assertNotIn("AC 17", out_line)
            self.assertNotIn("12/22", out_line)
            self.assertNotIn("DC 14", out_line)
            self.assertNotIn("3 spell slots", out_line)
            self.assertNotIn("(14)", out_line)
            self.assertNotIn("2/3 successes", out_line)

    def test_short_rest_stripped_for_enemy_viewer(self) -> None:
        rest_record = {
            "taken": True,
            "after_room_index": 0,
            "after_room_id": "room-1",
            "per_pc": {
                "pc-bram": {
                    "hp_before": 5,
                    "hp_after": 19,
                    "hit_dice_spent": 2,
                    "hit_dice_remaining": 1,
                    "resources_recovered": {"second_wind": 1},
                    "slots_recovered": {},
                },
                "pc-talia": {
                    "hp_before": 8,
                    "hp_after": 11,
                    "hit_dice_spent": 1,
                    "hit_dice_remaining": 2,
                    "resources_recovered": {},
                    "slots_recovered": {"1": 2, "2": 1},
                },
            },
        }
        enemy_ctx = {
            "dungeon_name": "Sunken Ossuary",
            "room_name": "Hall of Broken Pillars",
            "next_room_name": "Chamber of Embers",
            "room_index": 0,
            "total_rooms": 3,
            "pc_names": {"pc-bram": "Bram Ironhand", "pc-talia": "Talia Spark"},
            "viewer_side": "enemy",
        }

        clean_rest = sanitize_short_rest_for_narration(rest_record, enemy_ctx)
        self.assertTrue(clean_rest["taken"])
        self.assertEqual(clean_rest["per_pc"], {})

        # Offline narrator (all styles): qualitative line only, zero exact HP/HD/slots/resources.
        for style in DM_STYLES:
            line = OfflineNarrator(style=style).narrate_short_rest(rest_record, enemy_ctx)
            self.assertIn("Chamber of Embers", line)
            for leaked in ("+14 HP", "+3 HP", "2 HD", "1 HD", "Bram Ironhand", "Talia Spark", "arcane power", "class reserves"):
                self.assertNotIn(leaked, line, f"Short-rest leaked {leaked!r} for enemy viewer ({style}): {line}")

        # LLM narrator: prompt payload must not contain opposing per_pc HP or spell slots.
        captured: list[dict[str, Any]] = []

        def fake_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
            captured.append(json.loads(payload["messages"][-1]["content"]))
            return {"choices": [{"message": {"content": "The intruders pause beyond the archway to catch their breath."}}]}

        llm_narr = LLMNarrator("openai-compat:local-model", style="classic", http_transport=fake_transport)
        out = llm_narr.narrate_short_rest(rest_record, enemy_ctx)
        self.assertTrue(out)
        self.assertEqual(len(captured), 1)
        sent_rest = captured[0]["facts"]["rest"]
        self.assertTrue(sent_rest["taken"])
        self.assertEqual(sent_rest["per_pc"], {})
        blob = json.dumps(captured[0])
        for secret_field in ("hp_before", "hp_after", "hit_dice_spent", "slots_recovered", "resources_recovered", "second_wind"):
            self.assertNotIn(secret_field, blob)

    def test_secret_scrubbing_red_team(self) -> None:
        # Build fake secrets dynamically so no raw token literal ever appears in source.
        fake_sk = "sk-" + "TestSecretKey1234567890"
        fake_bearer = "Bearer " + "AbCdEfGhIjKlMnOpQrStUvWx"
        fake_aiza = "AIza" + "SyFakeKeyValue987654321"
        fake_ghp = "ghp_" + "AbCdEfGhIjKlMnOpQrStUvWxYz1234"
        explicit_custom = "-".join(("my", "custom", "narrator", "val", "9988"))

        def leaky_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
            return {
                "choices": [
                    {
                        "message": {
                            "content": (
                                f"Attack lands with {fake_sk} and {fake_bearer} "
                                f"and {fake_aiza} and {fake_ghp} and {explicit_custom}!"
                            )
                        }
                    }
                ]
            }

        narr = LLMNarrator(
            "openai-compat:test",
            style="classic",
            api_key=explicit_custom,
            http_transport=leaky_transport,
        )
        out = narr.narrate_scene(_sample_scene_context())
        for secret in (fake_sk, fake_aiza, fake_ghp, explicit_custom):
            self.assertNotIn(secret, out)
        self.assertNotIn("AbCdEfGhIjKlMnOpQrStUvWx", out)
        self.assertIn("[REDACTED]", out)

    def test_py311_ast_and_zero_forbidden_imports(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        narrator_path = repo_root / "src" / "srd2024" / "arena" / "narrator.py"
        source = narrator_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(narrator_path), feature_version=(3, 11))

        imported_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module)

        for forbidden in ("random", "srd2024.compiler", "srd2024.rules_compiler", "compiler", "rules_compiler"):
            self.assertFalse(
                any(m == forbidden or m.startswith(forbidden + ".") for m in imported_modules),
                f"Forbidden import {forbidden!r} found in narrator.py",
            )


if __name__ == "__main__":
    unittest.main()
