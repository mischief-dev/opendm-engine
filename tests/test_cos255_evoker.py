"""COS-255 (Patrick, Dec 23: "yes and fill the engine gaps"): the Evoker's level 3 features.

- Potent Cantrip: a damaging cantrip that misses its attack roll, or whose save the target makes, still
  deals half its damage and nothing else (no Ray of Frost slow); the log says Potent Cantrip did it.
- Evocation Savant: ``evocation_savant`` on the character spec, the free Wizard Evocation spells (two of
  level 1-2 at level 3, one more per new slot level), validated and kept on the sheet.
- Both features are graded as modeled in the compiled rules."""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path
from typing import Any

from srd2024.engine.character import compile_character, evocation_savant_allowance
from srd2024.engine.combat import step
from srd2024.engine.store import RulesStore

REPO_ROOT = Path(__file__).resolve().parents[1]
RULES_PATH = REPO_ROOT / "dist" / "rules.json"


def _spec(level: int = 3, **over: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "name": "Mira",
        "species": "human",
        "background": "sage",
        "background_asi": {"int": 2, "con": 1},
        "class": "wizard",
        "level": level,
        "ability_method": "standard_array",
        "base_abilities": {"str": 8, "dex": 13, "con": 14, "int": 15, "wis": 12, "cha": 10},
        "origin_feat": "magic-initiate",
        "cantrips": ["fire-bolt", "ray-of-frost", "acid-splash"],
        "prepared_spells": ["magic-missile", "shield", "misty-step", "sleep", "burning-hands", "detect-magic"],
        "skill_proficiencies": ["arcana", "history"],
    }
    if level >= 3:
        spec["subclass"] = "evoker"
    spec.update(over)
    return spec


def _codes(issues: list[dict[str, Any]]) -> list[str]:
    return [i["code"] for i in issues]


class _Rules:
    rules: RulesStore

    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()


def _sb(rules: RulesStore, **over: Any) -> dict[str, Any]:
    res = compile_character(_spec(**over), rules)
    assert res["valid"], res["errors"]
    return res["statblock"]


def _plain_wizard(sb: dict[str, Any]) -> dict[str, Any]:
    """The same caster with no Evoker features (the control)."""
    out = copy.deepcopy(sb)
    out["subclass"] = None
    out["features"] = [f for f in out["features"] if not str(f).startswith("evoker-")]
    return out


def _fight(rules: RulesStore, sb: dict[str, Any], monster: str = "ogre") -> dict[str, Any]:
    res = step(None, {"type": "start_encounter", "encounter_id": "cos255", "seed": 7, "combatants": [
        {"id": "mira", "side": "party", "statblock": sb, "position": {"x": 0, "y": 0}},
        {"id": "foe", "side": "enemy", "monster": monster, "position": {"x": 30, "y": 0}},
    ]}, rules, roll_overrides=[20, 1])
    assert res["status"] == "ok", res.get("error")
    return res["state"]


def _cast(rules: RulesStore, st: dict[str, Any], spell: str, rolls: list[int], **extra: Any) -> dict[str, Any]:
    res = step(st, {"type": "cast_spell", "actor_id": "mira", "spell": spell, "target_ids": ["foe"], **extra}, rules,
               roll_overrides=rolls)
    assert res["status"] == "ok", res.get("error")
    return res


def _hp(res: dict[str, Any]) -> int:
    return int(res["state"]["combatants"]["foe"]["hp"])


class TestPotentCantrip(_Rules, unittest.TestCase):
    def test_a_missed_cantrip_attack_still_deals_half(self) -> None:
        st = _fight(self.rules, _sb(self.rules))
        hp0 = int(st["combatants"]["foe"]["hp"])
        res = _cast(self.rules, st, "fire-bolt", [2, 9])  # d20 2 misses; 1d10 = 9 -> 4
        self.assertEqual(hp0 - _hp(res), 4)
        pc = [e for e in res["events"] if e.get("type") == "potent_cantrip"]
        self.assertEqual(len(pc), 1)
        self.assertEqual((pc[0]["trigger"], pc[0]["spell"], pc[0]["damage"], pc[0]["target_id"]),
                         ("miss", "fire-bolt", 4, "foe"))
        hooks = " ".join(res["narrative_hooks"])
        self.assertIn("misses", hooks)
        self.assertIn("Potent Cantrip: Ogre still takes 4 fire damage (half, no other effect).", hooks)

    def test_a_natural_one_is_still_a_miss_for_potent_cantrip(self) -> None:
        st = _fight(self.rules, _sb(self.rules))
        hp0 = int(st["combatants"]["foe"]["hp"])
        res = _cast(self.rules, st, "fire-bolt", [1, 7])
        self.assertEqual(hp0 - _hp(res), 3)

    def test_a_plain_wizard_misses_for_nothing(self) -> None:
        st = _fight(self.rules, _plain_wizard(_sb(self.rules)))
        hp0 = int(st["combatants"]["foe"]["hp"])
        res = _cast(self.rules, st, "fire-bolt", [2, 9])
        self.assertEqual(_hp(res), hp0)
        self.assertFalse([e for e in res["events"] if e.get("type") == "potent_cantrip"])
        self.assertNotIn("Potent Cantrip", json.dumps(res))

    def test_a_hit_is_unchanged(self) -> None:
        for sb in (_sb(self.rules), _plain_wizard(_sb(self.rules))):
            st = _fight(self.rules, sb)
            hp0 = int(st["combatants"]["foe"]["hp"])
            res = _cast(self.rules, st, "fire-bolt", [18, 9])
            self.assertEqual(hp0 - _hp(res), 9)
            self.assertFalse([e for e in res["events"] if e.get("type") == "potent_cantrip"])

    def test_no_additional_effect_on_a_miss(self) -> None:
        st = _fight(self.rules, _sb(self.rules))
        hp0 = int(st["combatants"]["foe"]["hp"])
        res = _cast(self.rules, st, "ray-of-frost", [2, 8])  # 1d8 = 8 -> 4, and no slow
        self.assertEqual(hp0 - _hp(res), 4)
        effects = res["state"]["combatants"]["foe"].get("active_effects") or []
        self.assertFalse([e for e in effects if e.get("kind") == "slow"], effects)
        hit = _cast(self.rules, _fight(self.rules, _sb(self.rules)), "ray-of-frost", [18, 8])
        self.assertTrue([e for e in hit["state"]["combatants"]["foe"]["active_effects"] if e.get("kind") == "slow"])

    def test_a_save_made_against_a_cantrip_still_costs_half(self) -> None:
        st = _fight(self.rules, _sb(self.rules), monster="goblin-warrior")
        hp0 = int(st["combatants"]["foe"]["hp"])
        res = _cast(self.rules, st, "acid-splash", [6, 20])  # 1d6 = 6, save d20 20 -> made: 3
        self.assertEqual(hp0 - _hp(res), 3)
        pc = [e for e in res["events"] if e.get("type") == "potent_cantrip"]
        self.assertEqual([(e["trigger"], e["damage"]) for e in pc], [("save", 3)])
        self.assertIn("succeeds and takes 3 acid damage (Potent Cantrip: half, no other effect).",
                      " ".join(res["narrative_hooks"]))

    def test_a_plain_wizard_whose_save_is_made_deals_nothing(self) -> None:
        st = _fight(self.rules, _plain_wizard(_sb(self.rules)), monster="goblin-warrior")
        hp0 = int(st["combatants"]["foe"]["hp"])
        res = _cast(self.rules, st, "acid-splash", [6, 20])
        self.assertEqual(_hp(res), hp0)

    def test_a_failed_save_is_unchanged(self) -> None:
        st = _fight(self.rules, _sb(self.rules), monster="ogre")
        hp0 = int(st["combatants"]["foe"]["hp"])
        res = _cast(self.rules, st, "acid-splash", [6, 1])
        self.assertEqual(hp0 - _hp(res), 6)
        self.assertFalse([e for e in res["events"] if e.get("type") == "potent_cantrip"])

    def test_a_leveled_spell_is_not_a_cantrip(self) -> None:
        sb = _sb(self.rules)
        sb["spellcasting"]["prepared_spells"] = list(sb["spellcasting"]["prepared_spells"]) + ["scorching-ray"]
        st = _fight(self.rules, sb)
        hp0 = int(st["combatants"]["foe"]["hp"])
        res = _cast(self.rules, st, "scorching-ray", [2, 2, 2, 6, 6, 6, 6, 6, 6], slot_level=2)
        self.assertEqual(_hp(res), hp0)
        self.assertFalse([e for e in res["events"] if e.get("type") == "potent_cantrip"])

    def test_an_evoker_by_subclass_and_level_alone_has_it(self) -> None:
        """A sheet compiled before the feature was listed (Evoker, level 3) still gets it."""
        sb = _sb(self.rules)
        sb["features"] = [f for f in sb["features"] if f != "evoker-potent-cantrip"]
        st = _fight(self.rules, sb)
        hp0 = int(st["combatants"]["foe"]["hp"])
        self.assertEqual(hp0 - _hp(_cast(self.rules, st, "fire-bolt", [2, 9])), 4)


class TestEvocationSavant(_Rules, unittest.TestCase):
    def test_the_allowance_follows_new_slot_levels(self) -> None:
        self.assertEqual([evocation_savant_allowance("wizard", "evoker", lv, ms) for lv, ms in
                          ((2, 1), (3, 2), (4, 2), (5, 3), (7, 4), (9, 5), (17, 9))], [0, 2, 2, 3, 4, 5, 9])
        self.assertEqual(evocation_savant_allowance("wizard", None, 5, 3), 0)
        self.assertEqual(evocation_savant_allowance("sorcerer", "evoker", 5, 3), 0)

    def test_two_evocation_spells_at_level_3_are_on_the_sheet(self) -> None:
        res = compile_character(_spec(evocation_savant=["scorching-ray", "shatter"]), self.rules)
        self.assertTrue(res["valid"], res["errors"])
        sc = res["statblock"]["spellcasting"]
        self.assertEqual(sc["evocation_savant"], ["scorching-ray", "shatter"])
        self.assertNotIn("scorching-ray", sc["prepared_spells"])  # the spellbook, not prepared
        self.assertNotIn("evocation_savant_unselected", _codes(res["warnings"]))
        self.assertIn("evoker-evocation-savant", res["statblock"]["features"])

    def test_none_chosen_is_a_warning_and_the_sheet_stays_valid(self) -> None:
        res = compile_character(_spec(), self.rules)
        self.assertTrue(res["valid"], res["errors"])
        self.assertIn("evocation_savant_unselected", _codes(res["warnings"]))
        self.assertNotIn("evocation_savant", res["statblock"]["spellcasting"])

    def test_one_of_two_is_under_selected(self) -> None:
        res = compile_character(_spec(evocation_savant=["shatter"]), self.rules)
        self.assertTrue(res["valid"])
        self.assertIn("evocation_savant_under_selected", _codes(res["warnings"]))

    def test_bad_picks_are_refused(self) -> None:
        cases = {
            "not_a_wizard_evocation_spell": ["sleep", "shatter"],  # Enchantment
            "spell_level_too_high": ["fireball", "shatter"],  # level 3 at level 3
            "not_a_leveled_spell": ["fire-bolt", "shatter"],  # a cantrip
            "evocation_savant_limit_exceeded": ["shatter", "scorching-ray", "magic-missile"],
            "unknown_spell": ["no-such-spell", "shatter"],
        }
        for code, picks in cases.items():
            res = compile_character(_spec(evocation_savant=picks), self.rules)
            self.assertFalse(res["valid"], code)
            self.assertIn(code, _codes(res["errors"]), code)
        twice = compile_character(_spec(evocation_savant=["shatter", "shatter", "scorching-ray"]), self.rules)
        self.assertTrue(twice["valid"], twice["errors"])  # a repeat is skipped, as in prepared_spells
        self.assertEqual(twice["statblock"]["spellcasting"]["evocation_savant"], ["shatter", "scorching-ray"])
        res = compile_character(_spec(evocation_savant="shatter"), self.rules)
        self.assertIn("invalid_evocation_savant", _codes(res["errors"]))

    def test_only_an_evoker_of_level_3_has_it(self) -> None:
        res = compile_character(_spec(level=2, evocation_savant=["shatter"]), self.rules)
        self.assertIn("evocation_savant_not_evoker", _codes(res["errors"]))
        lv2 = compile_character(_spec(level=2), self.rules)
        self.assertNotIn("evocation_savant_unselected", _codes(lv2["warnings"]))

    def test_a_new_slot_level_adds_one_of_that_level(self) -> None:
        spec = _spec(level=5, evocation_savant=["scorching-ray", "shatter", "fireball"],
                     prepared_spells=["magic-missile", "shield", "misty-step", "sleep", "burning-hands", "detect-magic",
                                      "fireball", "counterspell", "fly"])
        res = compile_character(spec, self.rules)
        self.assertTrue(res["valid"], res["errors"])
        self.assertEqual(res["statblock"]["spellcasting"]["evocation_savant"], ["scorching-ray", "shatter", "fireball"])
        anyorder = compile_character({**spec, "evocation_savant": ["fireball", "shatter", "scorching-ray"]}, self.rules)
        self.assertTrue(anyorder["valid"], anyorder["errors"])  # the level 3 one needn't come last
        two_high = compile_character({**spec, "evocation_savant": ["fireball", "lightning-bolt", "shatter"]}, self.rules)
        self.assertEqual(_codes(two_high["errors"]), ["spell_level_too_high"])  # only one of level 3 at level 5
        four = compile_character({**spec, "evocation_savant": ["scorching-ray", "shatter", "fireball", "lightning-bolt"]},
                                 self.rules)
        self.assertIn("evocation_savant_limit_exceeded", _codes(four["errors"]))


class TestCoverage(unittest.TestCase):
    def test_the_evoker_features_are_graded_as_modeled(self) -> None:
        ev = json.loads(RULES_PATH.read_text(encoding="utf-8"))["character_creation"]["subclasses"]["evoker"]
        self.assertEqual(ev["coverage"], "partial")
        self.assertEqual(ev["provenance"]["modeled_features"], ["evoker-evocation-savant", "evoker-potent-cantrip"])
        self.assertNotIn("feature:evoker-potent-cantrip", ev["provenance"]["unmodeled_clauses"])


if __name__ == "__main__":
    unittest.main()
