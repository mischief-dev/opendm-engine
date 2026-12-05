"""CoS 5338: Savage Attacker (an origin feat granted but never wired) and Cleave (which needed a
second target the opendm attack intent never names). On the lamplighters-vault prefabs.

Origin-feat audit of the five prefabs (feats as compiled):
- Savage Attacker (Torin, Bram): wired here.
- Alert (Bram, Kaelen, Aldric): Initiative Proficiency is in the compiled initiative (tested
  below). Initiative Swap needs a willing ally; an opendm game has one PC, so not applicable.
- Magic Initiate (Talia, Aldric): feat spellcasting, already wired (test_m6 / #126).
- Defense (Bram's Fighting Style feat, not an origin feat): the +1 AC is compiled.
No prefab has Lucky, Tough, Crafter, Healer, Musician, Skilled or Tavern Brawler.
"""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path
from typing import Any

from srd2024.engine.combat import _start_of_turn_traits, step  # noqa: F401 - the module under test
from srd2024.engine.store import RulesStore

from test_m6_class_features import _compile_ok, _start

PREFABS = json.loads((Path(__file__).parent / "fixtures/lamplighters_prefabs.json").read_text())


class _Base(unittest.TestCase):
    rules: RulesStore
    origin_feats = True  # what opendm's encounter start sets (CoS 5356)

    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def sb(self, who: str) -> dict[str, Any]:
        return _compile_ok(self.rules, copy.deepcopy(PREFABS[who]))

    def fight(self, who: str, *, g2: dict[str, int] | None = None) -> dict[str, Any]:
        cs = [{"id": "pc", "side": "party", "statblock": self.sb(who), "position": {"x": 0, "y": 0}},
              {"id": "g1", "side": "enemy", "monster": "goblin-warrior", "position": {"x": 5, "y": 0}, "hp": 40}]
        if g2 is not None:
            cs.append({"id": "g2", "side": "enemy", "monster": "goblin-warrior", "position": g2, "hp": 40})
        st = _start(self.rules, cs, init_rolls=[20, 1, 1][:len(cs)], origin_feats=self.origin_feats)
        return st

    def attack(self, st: dict[str, Any], weapon: str, rolls: list[int], target: str = "g1", **kw: Any):
        res = step(st, {"type": "attack", "actor_id": "pc", "target_id": target, "weapon": weapon, **kw},
                   self.rules, roll_overrides=rolls)
        self.assertEqual(res["status"], "ok", res.get("error"))
        return res


def _hp_lost(res: dict[str, Any], cid: str) -> int:
    return 40 - int(res["state"]["combatants"][cid]["hp"])


class SavageAttacker(_Base):
    def test_torin_rolls_the_damage_dice_twice_and_uses_the_higher(self) -> None:
        res = self.attack(self.fight("torin"), "greataxe", [15, 3, 10])
        ev = next(e for e in res["events"] if e["type"] == "savage_attacker")
        self.assertEqual((ev["totals"], ev["used"]), ([3, 10], 10))
        self.assertEqual(_hp_lost(res, "g1"), 10 + 3)  # the 10, + STR 3
        self.assertIn("Savage Attacker: Greataxe damage dice rolled twice (3 and 10); Torin Ironhide uses 10.",
                      res["narrative_hooks"])
        # the higher of the two, whichever came first
        res2 = self.attack(self.fight("torin"), "greataxe", [15, 11, 2])
        self.assertEqual(_hp_lost(res2, "g1"), 11 + 3)

    def test_once_per_turn_and_back_next_turn(self) -> None:
        st = self.fight("bram")
        st["combatants"]["pc"]["turn_resources"]["attacks_remaining"] = 2  # as with Extra Attack
        first = self.attack(st, "longsword", [15, 2, 7])
        self.assertTrue(any(e["type"] == "savage_attacker" for e in first["events"]))
        self.assertEqual(first["state"]["combatants"]["pc"]["turn_resources"]["attacks_remaining"], 1)
        again = self.attack(first["state"], "longsword", [15, 2])  # one damage die only: no second roll
        self.assertFalse(any(e["type"] == "savage_attacker" for e in again["events"]))
        self.assertEqual(_hp_lost(again, "g1") - _hp_lost(first, "g1"), 2 + 3)
        nxt = step(first["state"], {"type": "end_turn", "actor_id": "pc"}, self.rules)
        self.assertNotIn("savage_attacker_used", nxt["state"]["combatants"]["pc"]["turn_resources"])

    def test_a_miss_or_no_feat_rolls_once(self) -> None:
        miss = self.attack(self.fight("torin"), "greataxe", [2])
        self.assertFalse(any(e["type"] == "savage_attacker" for e in miss["events"]))
        kaelen = self.fight("kaelen")
        w = kaelen["combatants"]["pc"]["weapons"][0]["slug"]
        hit = self.attack(kaelen, w, [19, 3, 3, 3, 3])
        self.assertFalse(any(e["type"] == "savage_attacker" for e in hit["events"]))


class Cleave(_Base):
    def test_a_greataxe_hit_cleaves_the_goblin_beside_its_target(self) -> None:
        # Patrick's game: Goblin_1 stood 5 ft away and nothing happened.
        res = self.attack(self.fight("torin", g2={"x": 5, "y": 5}), "greataxe", [15, 3, 10, 15, 4])
        trig = next(e for e in res["events"] if e["type"] == "mastery_triggered" and e["mastery"] == "cleave")
        self.assertEqual(trig["cleave_target_id"], "g2")
        self.assertEqual(_hp_lost(res, "g2"), 4)  # no ability modifier on the Cleave attack's damage
        self.assertTrue(res["state"]["combatants"]["pc"]["turn_resources"]["cleave_used"])

    def test_no_second_creature_in_range_no_cleave(self) -> None:
        far = self.attack(self.fight("torin", g2={"x": 15, "y": 0}), "greataxe", [15, 3, 10])
        self.assertFalse(any(e.get("mastery") == "cleave" for e in far["events"]))
        alone = self.attack(self.fight("torin"), "greataxe", [15, 3, 10])
        self.assertFalse(any(e.get("mastery") == "cleave" for e in alone["events"]))

    def test_a_named_second_target_still_wins(self) -> None:
        st = self.fight("torin", g2={"x": 5, "y": 5})
        st["combatants"]["g3"] = copy.deepcopy(st["combatants"]["g2"])
        st["combatants"]["g3"].update(id="g3", position={"x": 0, "y": 5})
        res = self.attack(st, "greataxe", [15, 3, 10, 15, 4], cleave_target_id="g2")
        trig = next(e for e in res["events"] if e.get("mastery") == "cleave" and e["type"] == "mastery_triggered")
        self.assertEqual(trig["cleave_target_id"], "g2")


class LightOffhand(_Base):
    """omarchy 5354: Torin swung his greataxe, then got an off-hand handaxe attack. SRD 5.2 Light:
    the extra attack follows an Attack-action attack with a Light weapon this turn."""

    def _offhand(self, st, weapon):
        return step(st, {"type": "attack", "actor_id": "pc", "target_id": "g1", "weapon": weapon, "offhand": True},
                    self.rules, roll_overrides=[15, 3, 3])

    def test_no_offhand_after_a_heavy_weapon(self) -> None:
        st = self.attack(self.fight("torin"), "greataxe", [2])["state"]  # a miss still spent the Attack action
        from srd2024.engine.combat import compute_legal_actions
        self.assertNotIn("offhand_attack", compute_legal_actions(st, self.rules)["bonus_actions"])
        self.assertEqual(self._offhand(st, "handaxe")["status"], "invalid_intent")

    def test_no_offhand_first(self) -> None:
        self.assertEqual(self._offhand(self.fight("torin"), "handaxe")["status"], "invalid_intent")

    def test_offhand_after_a_light_weapon(self) -> None:
        st = self.fight("kaelen")
        light = [w["slug"] for w in st["combatants"]["pc"]["weapons"] if "light" in (w.get("properties") or [])]
        self.assertGreaterEqual(len(light), 2, light)
        st = self.attack(st, light[0], [2])["state"]
        from srd2024.engine.combat import compute_legal_actions
        self.assertIn("offhand_attack", compute_legal_actions(st, self.rules)["bonus_actions"])
        self.assertEqual(self._offhand(st, light[1])["status"], "ok")


    # opendm CoS 5759 (Patrick: "attack g1 with sword and follow with dagger" was Blocked, out of
    # attacks): the follow-up with the other Light weapon is the Light extra attack, flag or no flag.
    def _plain(self, st, weapon):
        return step(st, {"type": "attack", "actor_id": "pc", "target_id": "g1", "weapon": weapon},
                    self.rules, roll_overrides=[15, 3, 3])

    def test_a_plain_second_attack_with_the_other_light_weapon_is_the_light_extra_attack(self) -> None:
        st = self.fight("kaelen")
        ws = {w["slug"].split(":")[-1]: w for w in st["combatants"]["pc"]["weapons"]}
        self.assertIn("light", ws["shortsword"]["properties"])
        self.assertIn("light", ws["dagger"]["properties"])
        st = self.attack(st, "shortsword", [15, 3])["state"]
        res = self._plain(st, "dagger")
        self.assertEqual(res["status"], "ok", res.get("error"))
        tr = res["state"]["combatants"]["pc"]["turn_resources"]
        nick = ws["dagger"].get("mastery") == "nick" and ws["dagger"].get("mastery_active")
        if nick:  # Nick: part of the Attack action, the Bonus Action kept
            self.assertTrue(tr["nick_used"] and tr["bonus_action"])
        else:
            self.assertFalse(tr["bonus_action"])
        self.assertEqual(self._plain(res["state"], "shortsword")["status"], "invalid_intent")  # only one

    def test_the_same_light_weapon_twice_is_refused(self) -> None:
        st = self.attack(self.fight("kaelen"), "shortsword", [15, 3])["state"]
        self.assertEqual(self._plain(st, "shortsword")["status"], "invalid_intent")

    def test_after_the_bow_the_dagger_is_refused(self) -> None:
        st = self.fight("kaelen")
        bow = next(w["slug"] for w in st["combatants"]["pc"]["weapons"] if "light" not in (w.get("properties") or [])
                   and str(w.get("weapon_range") or "") != "melee")
        st = self.attack(st, bow, [15, 3])["state"]
        res = self._plain(st, "dagger")
        self.assertEqual(res["status"], "invalid_intent")
        self.assertIn("no Action or Extra Attacks remaining", res.get("error") or "")


class WithoutTheOption(_Base):
    """The arena and recorded traces: no origin_feats, the earlier rules (CoS 5356)."""

    origin_feats = False

    def test_one_damage_roll_no_automatic_cleave_and_the_old_offhand(self) -> None:
        res = self.attack(self.fight("torin", g2={"x": 5, "y": 5}), "greataxe", [15, 3])
        self.assertFalse(any(e["type"] == "savage_attacker" for e in res["events"]))
        self.assertFalse(any(e.get("mastery") == "cleave" for e in res["events"]))
        self.assertNotIn("origin_feats", res["state"])
        off = step(self.fight("torin"), {"type": "attack", "actor_id": "pc", "target_id": "g1",
                                          "weapon": "handaxe", "offhand": True}, self.rules, roll_overrides=[15, 3])
        self.assertEqual(off["status"], "ok")


class AlertInitiative(_Base):
    def test_alert_adds_proficiency_to_initiative(self) -> None:
        for who, alert in (("bram", True), ("kaelen", True), ("aldric", True), ("torin", False), ("talia", False)):
            sb = self.sb(who)
            self.assertEqual(sb["initiative"], sb["ability_mods"]["dex"] + (sb["proficiency_bonus"] if alert else 0), who)


if __name__ == "__main__":
    unittest.main()
