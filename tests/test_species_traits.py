"""SRD 5.2 species traits in combat (CoS 5260/5272): the opendm prefabs, one test per trait.

Patrick's Orc Barbarian (Torin) died twice in live play because Relentless Endurance never fired.
Each test uses the real prefab (tests/fixtures/lamplighters_prefabs.json, from opendm's
lamplighters-vault module): Torin orc, Kaelen halfling, Talia high elf, Bram and Aldric human.
"""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path
from typing import Any

from srd2024.engine.combat import (
    _StepTracker,
    _apply_damage_parts,
    _d20,
    _roll_save,
    compute_legal_actions,
    path_blockers,
    step,
)
from srd2024.engine.dice import DeterministicRNG
from srd2024.engine.store import RulesStore

from test_m6_class_features import _compile_ok, _start

PREFABS = json.loads((Path(__file__).parent / "fixtures/lamplighters_prefabs.json").read_text())


class _Base(unittest.TestCase):
    rules: RulesStore

    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def sb(self, who: str) -> dict[str, Any]:
        return _compile_ok(self.rules, copy.deepcopy(PREFABS[who]))

    def fight(self, who: str, *, hp: int | None = None, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        pc = {"id": "pc", "side": "party", "statblock": self.sb(who), "position": {"x": 0, "y": 0}, **(extra or {})}
        if hp is not None:
            pc["hp"] = hp
        return _start(self.rules, [pc, {"id": "g1", "side": "enemy", "monster": "goblin-warrior",
                                        "position": {"x": 5, "y": 0}, "hp": 40}], init_rolls=[20, 1])

    def hit(self, st: dict[str, Any], amount: int, dtype: str = "slashing") -> tuple[dict[str, Any], list[dict]]:
        s = copy.deepcopy(st)
        tr = _StepTracker(s)
        _apply_damage_parts(s, "pc", [{"amount": amount, "type": dtype}], self.rules, DeterministicRNG(1), tr,
                            source_id="g1")
        return s["combatants"]["pc"], tr.events


class RelentlessEndurance(_Base):
    """Torin's T13: a scimitar hit took him to 0 HP and he fell Unconscious."""

    def test_torin_drops_to_1_hp_instead_of_0_once(self) -> None:
        st = self.fight("torin", hp=5)
        pc, ev = self.hit(st, 6)
        self.assertEqual(pc["hp"], 1)
        self.assertNotIn("unconscious", {c.get("condition") for c in pc["conditions"]})
        self.assertEqual(pc["class_resources"]["relentless_endurance"]["remaining"], 0)
        self.assertIn("relentless_endurance", [e["type"] for e in ev])
        st["combatants"]["pc"] = pc
        pc2, ev2 = self.hit(st, 3)  # used: the next drop to 0 is a real one
        self.assertEqual(pc2["hp"], 0)
        self.assertIn("unconscious", {c.get("condition") for c in pc2["conditions"]})
        self.assertIn("pc_unconscious", [e["type"] for e in ev2])

    def test_killed_outright_is_still_dead(self) -> None:
        st = self.fight("torin", hp=5)
        pc, _ = self.hit(st, 5 + int(st["combatants"]["pc"]["hp_max"]))  # massive damage
        self.assertFalse(pc["alive"])
        self.assertEqual(pc["class_resources"]["relentless_endurance"]["remaining"], 1)

    def test_its_use_carries_between_encounters_and_recharges_on_a_long_rest(self) -> None:
        st = self.fight("torin", extra={"class_resources": {"relentless_endurance": {"remaining": 0}}})
        cr = st["combatants"]["pc"]["class_resources"]["relentless_endurance"]
        self.assertEqual((cr["max"], cr["remaining"], cr["recharge"]), (1, 0, "long_rest"))

    def test_only_the_orc_has_it(self) -> None:
        for who in ("bram", "kaelen", "talia", "aldric"):
            st = self.fight(who, hp=3)
            self.assertNotIn("relentless_endurance", st["combatants"]["pc"].get("class_resources") or {})
            self.assertEqual(self.hit(st, 5)[0]["hp"], 0, who)


class AdrenalineRush(_Base):
    def test_a_bonus_action_dash_with_temp_hp_equal_to_proficiency(self) -> None:
        st = self.fight("torin")
        legal = compute_legal_actions(st, self.rules)
        self.assertIn("adrenaline_rush", legal["class_features"])
        before = st["combatants"]["pc"]["movement_remaining_ft"]
        res = step(st, {"type": "class_feature", "actor_id": "pc", "feature": "adrenaline_rush"}, self.rules)
        self.assertEqual(res["status"], "ok", res.get("error"))
        pc = res["state"]["combatants"]["pc"]
        self.assertEqual(pc["movement_remaining_ft"], before + 30)
        self.assertEqual(pc["temp_hp"], 2)  # PB 2 at level 1
        self.assertFalse(pc["turn_resources"]["bonus_action"])
        self.assertTrue(pc["turn_resources"]["action"])
        cr = pc["class_resources"]["adrenaline_rush"]
        self.assertEqual((cr["max"], cr["remaining"], cr["recharge"]), (2, 1, "short_rest_all"))
        again = step(res["state"], {"type": "class_feature", "actor_id": "pc", "feature": "adrenaline_rush"}, self.rules)
        self.assertNotEqual(again["status"], "ok")  # no Bonus Action left

    def test_others_cant(self) -> None:
        st = self.fight("bram")
        self.assertNotIn("adrenaline_rush", compute_legal_actions(st, self.rules)["class_features"])
        res = step(st, {"type": "class_feature", "actor_id": "pc", "feature": "adrenaline_rush"}, self.rules)
        self.assertNotEqual(res["status"], "ok")


class Luck(_Base):
    def test_a_halflings_natural_1_is_rerolled(self) -> None:
        kaelen = self.fight("kaelen")["combatants"]["pc"]
        rng = DeterministicRNG(1)
        rng._overrides = [1, 14]  # noqa: SLF001 - the first d20 shows 1, the reroll 14
        d = _d20(kaelen, rng, "normal")
        self.assertEqual((d["chosen"], d["rolls"], d["luck"]["rerolled_from"]), (14, [14], [1]))

    def test_with_advantage_each_1_is_rerolled(self) -> None:
        kaelen = self.fight("kaelen")["combatants"]["pc"]
        rng = DeterministicRNG(1)
        rng._overrides = [1, 6, 3]  # noqa: SLF001
        d = _d20(kaelen, rng, "disadvantage")
        self.assertEqual(d["rolls"], [3, 6])
        self.assertEqual(d["chosen"], 3)

    def test_no_luck_no_reroll(self) -> None:
        bram = self.fight("bram")["combatants"]["pc"]
        rng = DeterministicRNG(1)
        rng._overrides = [1, 14]  # noqa: SLF001
        self.assertEqual(_d20(bram, rng, "normal")["chosen"], 1)

    def test_kaelens_attack_roll_of_1_is_rerolled(self) -> None:
        st = self.fight("kaelen")
        weapon = st["combatants"]["pc"]["weapons"][0]["slug"] if "slug" in st["combatants"]["pc"]["weapons"][0] \
            else st["combatants"]["pc"]["weapons"][0]["name"]
        res = step(st, {"type": "attack", "actor_id": "pc", "target_id": "g1", "weapon": weapon}, self.rules,
                   roll_overrides=[1, 19, 4])
        self.assertEqual(res["status"], "ok", res.get("error"))
        atk = next(e for e in res["events"] if e["type"] in ("attack_roll", "attack"))
        self.assertNotEqual(atk.get("chosen", atk.get("d20")), 1)


class BraveAndFeyAncestry(_Base):
    def save(self, who: str, **kw: Any) -> dict[str, Any]:
        st = self.fight(who)
        return _roll_save(st, "pc", "wis", 10, self.rules, DeterministicRNG(3), _StepTracker(st), **kw)

    def test_brave_gives_advantage_against_frightened(self) -> None:
        self.assertEqual(self.save("kaelen", against=["frightened"])["mode"], "advantage")
        self.assertEqual(self.save("kaelen", reason="end_turn_save_frightened")["mode"], "advantage")
        self.assertEqual(self.save("kaelen", against=["charmed"])["mode"], "normal")
        self.assertEqual(self.save("bram", against=["frightened"])["mode"], "normal")

    def test_fey_ancestry_gives_advantage_against_charmed(self) -> None:
        self.assertEqual(self.save("talia", reason="charm-person")["mode"], "advantage")  # the spell's on-fail
        self.assertEqual(self.save("talia", against=["charmed"])["mode"], "advantage")
        self.assertEqual(self.save("talia", against=["frightened"])["mode"], "normal")
        self.assertEqual(self.save("aldric", reason="charm-person")["mode"], "normal")


class HalflingNimbleness(_Base):
    def test_through_a_medium_hostile_but_not_a_large_one_for_others(self) -> None:
        kaelen = self.fight("kaelen")["combatants"]["pc"]
        bram = self.fight("bram")["combatants"]["pc"]
        medium = {"id": "o", "side": "enemy", "size": "Medium", "position": {"x": 5, "y": 0}, "alive": True}
        self.assertEqual(path_blockers(kaelen, [medium]), set())  # Small through Medium: one size larger
        self.assertEqual(path_blockers(bram, [medium]), {(5, 0)})
        small = {**medium, "size": "Small"}
        self.assertEqual(path_blockers(kaelen, [small]), {(5, 0)})  # same size still blocks


class StateShape(_Base):
    def test_only_pcs_with_a_combat_trait_carry_species_traits(self) -> None:
        want = {"torin": ["adrenaline-rush", "relentless-endurance"],
                "kaelen": ["brave", "halfling-nimbleness", "luck"],
                "talia": ["fey-ancestry"], "bram": None, "aldric": None}
        for who, traits in want.items():
            self.assertEqual(self.fight(who)["combatants"]["pc"].get("species_traits"), traits, who)

    def test_human_resourceful_heroic_inspiration(self) -> None:
        for who in ("bram", "aldric"):
            self.assertTrue(self.fight(who)["combatants"]["pc"]["heroic_inspiration"], who)
        self.assertFalse(self.fight("torin")["combatants"]["pc"]["heroic_inspiration"])


class TorinsRage(_Base):
    """CoS 5260: the save has hp only, so this checks the mechanics directly on Torin's own sheet."""

    def test_raging_halves_a_scimitar_and_adds_2_to_his_greataxe(self) -> None:
        st = self.fight("torin", hp=14)
        raged = step(st, {"type": "class_feature", "actor_id": "pc", "feature": "rage"}, self.rules)
        self.assertEqual(raged["status"], "ok", raged.get("error"))
        pc, _ = self.hit(raged["state"], 6, "slashing")
        self.assertEqual(pc["hp"], 11)  # 6 slashing halved to 3
        weapons = [w.get("slug") or w.get("name") for w in raged["state"]["combatants"]["pc"]["weapons"]]
        axe = next(w for w in weapons if "greataxe" in str(w).lower())
        plain = step(copy.deepcopy(st), {"type": "attack", "actor_id": "pc", "target_id": "g1", "weapon": axe},
                     self.rules, roll_overrides=[15, 6])
        hot = step(raged["state"], {"type": "attack", "actor_id": "pc", "target_id": "g1", "weapon": axe},
                   self.rules, roll_overrides=[15, 6])
        hp = lambda r: r["state"]["combatants"]["g1"]["hp"]  # noqa: E731
        self.assertEqual(hp(plain) - hp(hot), 2)


if __name__ == "__main__":
    unittest.main()
