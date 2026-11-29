"""#158: the expected-damage hint that reaction_policy "conserve" uses must match the damage the hit actually rolls.

Each Shield caller now builds it from the same dice selection as its damage path (shared helpers), and applies the
target's immunity, resistance and vulnerability the way `_apply_damage_parts` does. Table-driven over the repros in
the issue. The hint is captured by wrapping `_maybe_reactive_shield`; only "conserve" reads it, so nothing here
changes "auto" play.
"""

from __future__ import annotations

import copy
import unittest
from typing import Any
from unittest import mock

from srd2024.arena import load_scenario
from srd2024.arena.builder import build_pc_preset
from srd2024.engine import combat
from srd2024.engine.character import compile_character
from srd2024.engine.combat import _set_shield, _StepTracker, step
from srd2024.engine.dice import DeterministicRNG
from srd2024.engine.store import RulesStore


class _Recorder:
    def __init__(self) -> None:
        self.hints: list[float] = []

    def __call__(self, *args: Any, **kwargs: Any) -> None:
        self.hints.append(float(kwargs.get("expected_damage")))
        return None  # never cast; we only read the hint


class TestConserveExpectedDamage(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def _start(self, sid: str, extra: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        scen = load_scenario(sid, self.rules)
        combatants = copy.deepcopy(scen["combatants"]) + (extra or [])
        return step(None, {"type": "start_encounter", "seed": 3, "combatants": combatants}, self.rules)["state"]

    @staticmethod
    def _adjacent(st: dict[str, Any], attacker: str, target: str) -> None:
        for i, cid in enumerate(st["combatants"]):
            st["combatants"][cid]["position"] = {"x": 100 + 10 * i, "y": 100}
        st["combatants"][attacker]["position"] = {"x": 0, "y": 0}
        st["combatants"][target]["position"] = {"x": 5, "y": 0}

    def _hint_weapon(self, st, attacker, target, weapon_slug, **kw) -> float:
        rec = _Recorder()
        weapon = next(w for w in st["combatants"][attacker]["weapons"] if w["slug"] == weapon_slug)
        with mock.patch.object(combat, "_maybe_reactive_shield", rec):
            combat._resolve_single_weapon_attack(
                st, attacker, target, weapon, self.rules, DeterministicRNG(seed=1, roll_overrides=[19, 19]),
                _StepTracker(st), **kw,
            )
        self.assertEqual(len(rec.hints), 1)
        return rec.hints[0]

    def _hint_step(self, st, intent, overrides=(19, 19)) -> list[float]:
        rec = _Recorder()
        with mock.patch.object(combat, "_maybe_reactive_shield", rec):
            r = step(st, intent, self.rules, roll_overrides=list(overrides))
        self.assertEqual(r["status"], "ok", r.get("error"))
        return rec.hints

    # -- 1. weapons ---------------------------------------------------------------------------------------------

    def test_weapon_hints(self) -> None:
        st = self._start("crypt-of-ghouls")
        self._adjacent(st, "pc-aldric", "ghoul-1")
        aldric = st["combatants"]["pc-aldric"]
        cases = [
            # Longsword 1d8+4 one-handed: 4.5 + 4
            ("one-handed longsword", "pc-aldric", "longsword", {}, 8.5),
            # Versatile die when two-handed (Shield doffed first, #132): 1d10+4
            ("two-handed longsword", "pc-aldric", "longsword", {"two_handed": True}, 9.5),
        ]
        _set_shield(aldric, False)
        for label, att, wslug, kw, want in cases:
            with self.subTest(label):
                self.assertAlmostEqual(self._hint_weapon(st, att, "ghoul-1", wslug, **kw), want)
        # Off-hand without the fighting style drops a positive mod: Lyra's dagger 1d4 (+1 dropped) = 2.5.
        st2 = self._start("crypt-of-ghouls")
        self._adjacent(st2, "pc-lyra", "ghoul-1")
        with self.subTest("off-hand dagger"):
            self.assertAlmostEqual(self._hint_weapon(st2, "pc-lyra", "ghoul-1", "dagger", omit_positive_mod=True), 2.5)

    def test_weapon_hint_includes_sneak_attack(self) -> None:
        st = self._start("wyrmling-lair")
        kaelen = next(c for c in st["combatants"] if c == "pc-kaelen")
        target = next(c for c, v in st["combatants"].items() if v.get("side") == "enemy")
        self._adjacent(st, kaelen, target)
        # Advantage (override) triggers Sneak Attack: shortsword 1d6+4 (7.5) + 3d6 at L5 (10.5) = 18.0
        hint = self._hint_weapon(st, kaelen, target, "shortsword", advantage_override=True)
        expected = 7.5 + 10.5
        t = st["combatants"][target]
        if "piercing" in {str(x).split(":")[-1] for x in t.get("damage_resistances") or []}:
            expected /= 2
        self.assertAlmostEqual(hint, expected)

    # -- 2. monsters --------------------------------------------------------------------------------------------

    def test_monster_hints(self) -> None:
        base = self._start("goblin-ambush")
        cases = [
            ("normal", {}, False, 5.5),                                     # Scimitar 1d6+2
            ("with advantage", {}, True, 8.0),                              # + the Advantage rider 1d4
            # Resistance deals amount // 2 per roll: E[(1d6+2) // 2] = 2.5, not 5.5 / 2 (CTO r1 MF1)
            ("slashing resistance", {"damage_resistances": ["slashing"]}, False, 2.5),
            ("slashing immunity", {"damage_immunities": ["slashing"]}, False, 0.0),
            ("slashing vulnerability", {"damage_vulnerabilities": ["slashing"]}, False, 11.0),
        ]
        for label, defenses, adv, want in cases:
            with self.subTest(label):
                st = copy.deepcopy(base)
                st["active_index"] = st["turn_order"].index("goblin-1")
                self._adjacent(st, "goblin-1", "pc-talia")
                st["combatants"]["pc-talia"].update(defenses)
                intent = {"type": "attack", "actor_id": "goblin-1", "action": "Scimitar", "target_ids": ["pc-talia"]}
                if adv:
                    intent["advantage_override"] = True
                hints = self._hint_step(st, intent, overrides=(19, 19, 3, 3, 3))
                self.assertEqual(len(hints), 1)
                self.assertAlmostEqual(hints[0], want)

    def test_resisted_scimitar_against_11_hp_skips_shield_under_conserve(self) -> None:
        """Boundary: 25% of 11 HP is 2.75. A resisted Scimitar expects 2.5 (floor-half), so conserve keeps the slot;
        unresisted (5.5) it casts."""
        base = self._start("goblin-ambush")
        for label, defenses, want_shield in (("resisted", {"damage_resistances": ["slashing"]}, False),
                                             ("unresisted", {}, True)):
            with self.subTest(label):
                st = copy.deepcopy(base)
                st["active_index"] = st["turn_order"].index("goblin-1")
                self._adjacent(st, "goblin-1", "pc-talia")
                st["combatants"]["pc-talia"].update(hp=11, hp_max=20, reaction_policy="conserve", **defenses)
                self.assertEqual(st["combatants"]["pc-talia"]["spellcasting"]["slots"], {"1": 2}, "not the last slot")
                r = step(st, {"type": "attack", "actor_id": "goblin-1", "action": "Scimitar", "target_ids": ["pc-talia"]},
                         self.rules, roll_overrides=[9, 3, 3])
                self.assertEqual(r["status"], "ok", r.get("error"))
                cast = any(e["type"] == "spell_cast" and e.get("spell") == "shield" for e in r["events"])
                self.assertEqual(cast, want_shield)

    # -- 3. spell attacks ---------------------------------------------------------------------------------------

    def test_spell_hints(self) -> None:
        st = self._start("crypt-of-ghouls")
        # Guiding Bolt upcast to L2: 4d6 + 1d6 = 5d6 = 17.5 (Dorian, cleric L5)
        st_gb = copy.deepcopy(st)
        st_gb["active_index"] = st_gb["turn_order"].index("pc-dorian")
        self._adjacent(st_gb, "pc-dorian", "ghoul-1")
        hints = self._hint_step(st_gb, {"type": "cast_spell", "actor_id": "pc-dorian", "spell": "guiding-bolt",
                                        "slot_level": 2, "target_ids": ["ghoul-1"]})
        with self.subTest("guiding bolt at L2"):
            self.assertEqual(hints, [17.5])
        # Fire Bolt at L5 is 2d10 (11); against fire resistance, E[2d10 // 2] = 5.25.
        st_fb = copy.deepcopy(st)
        st_fb["active_index"] = st_fb["turn_order"].index("pc-lyra")
        self._adjacent(st_fb, "pc-lyra", "ghoul-1")
        st_fb["combatants"]["ghoul-1"]["damage_resistances"] = ["fire"]
        hints = self._hint_step(st_fb, {"type": "cast_spell", "actor_id": "pc-lyra", "spell": "fire-bolt",
                                        "target_ids": ["ghoul-1"]})
        with self.subTest("fire bolt vs fire resistance"):
            self.assertEqual(len(hints), 1)
            self.assertAlmostEqual(hints[0], 5.25)

    def test_eldritch_blast_hint_is_per_beam(self) -> None:
        spec = build_pc_preset("warlock", 5, self.rules)
        sb = compile_character(spec, self.rules)["statblock"]
        st = self._start("goblin-ambush", [{"id": "pc-wl", "side": "party", "statblock": sb, "position": {"x": 0, "y": 0}}])
        st["active_index"] = st["turn_order"].index("pc-wl")
        self._adjacent(st, "pc-wl", "goblin-1")
        st["combatants"]["goblin-1"]["hp"] = st["combatants"]["goblin-1"]["hp_max"] = 200
        hints = self._hint_step(st, {"type": "cast_spell", "actor_id": "pc-wl", "spell": "eldritch-blast",
                                     "target_ids": ["goblin-1", "goblin-1"]}, overrides=(19,) * 12)
        self.assertTrue(hints)
        # Two beams at L5, each 1d10 force (no Agonizing Blast in the preset): 5.5 per beam, not 2d10.
        for h in hints:
            self.assertAlmostEqual(h, 5.5)


if __name__ == "__main__":
    unittest.main()
