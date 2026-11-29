"""#335: srd-web shows party classes and a read-only character sheet.

`GET /api/sheet?id=<pc>` returns one party PC's sheet: the compiled statblock plus the live HP, AC and conditions the
seat already sees. It is read-only (no state, decision, log or trace change), it is only served to a party-side seat
(a DM seat would learn opposing AC/HP/slots), and `/api/state` carries `party_info` class labels on the same terms.
"""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path
from typing import Any

from srd2024.arena.web_server import TabletopConfig, character_sheet, party_class_info
from srd2024.engine.character import compile_character
from srd2024.engine.store import RulesStore
from tests.test_stage5_web_tabletop import _goblin, _Live

_ALDRIC = json.loads(
    (Path(__file__).resolve().parents[1] / "examples" / "characters" / "aldric-paladin-1.json").read_text("utf-8")
)


class TestCharacterSheetEndpoint(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def _live(self, config: TabletopConfig) -> _Live:
        live = _Live(config, self.rules)
        self.addCleanup(live.close)
        status, _ = live.api("POST", "/api/start", {})
        self.assertEqual(status, 200)
        return live

    def test_party_info_labels_and_full_sheet_for_the_active_pc(self) -> None:
        live = self._live(_goblin())
        st = live.state()
        self.assertEqual(st["status"], "awaiting_input")
        self.assertEqual(st["party_info"]["pc-bram"]["label"], "Fighter 1")
        self.assertEqual(st["party_info"]["pc-talia"]["label"], "Wizard 1")
        self.assertEqual(set(st["party_info"]), {"pc-bram", "pc-talia"}, "no enemy in party_info")

        status, sheet = live.api("GET", "/api/sheet?id=pc-bram")
        self.assertEqual(status, 200, sheet)
        self.assertEqual(sheet["live"], "self")
        self.assertEqual([a["key"] for a in sheet["abilities"]], ["str", "dex", "con", "int", "wis", "cha"])
        self.assertTrue(next(a for a in sheet["abilities"] if a["key"] == "str")["save_proficient"])
        self.assertEqual(len(sheet["skills"]), 18)
        self.assertTrue(next(k for k in sheet["skills"] if k["key"] == "athletics")["proficient"])
        sword = next(w for w in sheet["weapons"] if w["name"] == "Longsword")
        self.assertEqual(sword["mastery"], "sap")
        self.assertEqual(sword["damage"], "1d8+3 slashing")
        self.assertEqual(sheet["hp"], st["view"]["self"]["hp"])
        self.assertEqual(sheet["ac"], st["view"]["self"]["ac"])
        self.assertEqual(sheet["resources"]["second_wind"], {"remaining": 2, "max": 2})
        self.assertIsNotNone(sheet["hit_dice"])
        self.assertIn("savage-attacker", sheet["feats"])
        self.assertIsNone(sheet["spellcasting"])

    def test_ally_sheet_shows_maximums_not_live_resources(self) -> None:
        live = self._live(_goblin())
        status, sheet = live.api("GET", "/api/sheet?id=pc-talia")
        self.assertEqual(status, 200, sheet)
        self.assertEqual(sheet["live"], "ally")
        self.assertIsNone(sheet["spellcasting"]["slots"], "an ally's live slots aren't in this seat's view")
        self.assertEqual(sheet["spellcasting"]["slots_max"], {"1": 2})
        self.assertIn("magic-missile", sheet["spellcasting"]["prepared_spells"])
        self.assertIsNone(sheet["heroic_inspiration"])
        self.assertIsNone(sheet["hit_dice"])

    def test_sheet_is_read_only(self) -> None:
        live = self._live(_goblin())
        before = live.state()
        for cid in ("pc-bram", "pc-talia", "pc-bram"):
            self.assertEqual(live.api("GET", f"/api/sheet?id={cid}")[0], 200)
        after = live.state()
        self.assertEqual(before, after, "reading a sheet must not change the session")

    def test_refusals(self) -> None:
        live = self._live(_goblin())
        self.assertEqual(live.api("GET", "/api/sheet?id=goblin-1")[0], 404, "enemies have no sheet")
        self.assertEqual(live.api("GET", "/api/sheet")[0], 400)
        self.assertEqual(live.api("GET", "/api/sheet?id=pc-bram&id=pc-talia")[0], 400)
        self.assertEqual(live.api("GET", "/api/sheet?id=pc-bram&x=1")[0], 400)
        self.assertEqual(live.api("GET", "/api/sheet?id=%3Cscript%3E")[0], 400)
        status, _, _ = live.raw("GET", "/api/sheet?id=pc-bram")  # no bearer token
        self.assertEqual(status, 401)

    def test_dm_seat_gets_no_sheets_or_class_labels(self) -> None:
        live = self._live(_goblin(play_as="dm"))
        st = live.state()
        self.assertEqual(st["status"], "awaiting_input")
        self.assertEqual(st["view"]["self"]["side"], "enemy")
        self.assertEqual(st["party_info"], {})
        status, body = live.api("GET", "/api/sheet?id=pc-bram")
        self.assertEqual(status, 403, body)

    def test_dungeon_party_has_sheets_and_short_rest_uses_the_carryover(self) -> None:
        # Seed 3: the human seat ends its turns until the AI party clears room 1, so the screen is the Short Rest
        # intermission. Labels and sheets must already work there, from the carryover. (#129b: AI seats now use
        # reaction_policy "conserve", so room 1 no longer ends before the human's first turn; it takes a few turns.)
        live = self._live(TabletopConfig(dungeon="ashfall-keep", play_as="pc-aldric", seed=3))
        st = live.state()
        for _ in range(60):
            if st["status"] != "awaiting_input":
                break
            live.api("POST", "/api/action", {"kind": "end_turn"})
            st = live.state()
        self.assertEqual(st["status"], "short_rest")
        self.assertEqual(set(st["party_info"]), {"pc-aldric", "pc-kaelen", "pc-seren", "pc-dorian", "pc-lyra"})
        summary = st["dungeon_progress"]["party_summary"]["pc-lyra"]
        status, sheet = live.api("GET", "/api/sheet?id=pc-lyra")
        self.assertEqual(status, 200, sheet)
        self.assertIn("Wizard", sheet["label"])
        self.assertEqual(sheet["live"], "self")
        self.assertEqual(sheet["hp"], summary["hp"])
        self.assertEqual(sheet["spellcasting"]["slots"], summary["slots"])
        self.assertEqual(live.state(), st, "reading a sheet during the rest changes nothing")

    def test_dm_dungeon_short_rest_has_no_party_detail(self) -> None:
        live = self._live(TabletopConfig(dungeon="ashfall-keep", play_as="dm", seed=3))
        st = live.state()
        self.assertEqual(st["party_info"], {})
        self.assertEqual(live.api("GET", "/api/sheet?id=pc-lyra")[0], 403)


class TestCharacterSheetBuilder(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = RulesStore()

    def test_magic_initiate_picks_and_subclass_label(self) -> None:
        spec = copy.deepcopy(_ALDRIC)
        spec["feat_spells"] = [{"feat": "magic-initiate", "list": "cleric", "ability": "wis",
                                "cantrips": ["guidance", "sacred-flame"], "spell": "healing-word"}]
        sb = compile_character(spec, self.rules)["statblock"]
        view = {"self": {"id": "other"}, "allies": [{"id": "pc-aldric", "hp": 7, "ac": 18, "conditions": ["prone"],
                                                       "effects": [], "alive": True}]}
        sheet = character_sheet({"id": "pc-aldric", "name": "Aldric", "statblock": sb}, view)
        self.assertEqual(sheet["feat_spellcasting"][0]["cantrips"], ["guidance", "sacred-flame"])
        self.assertEqual(sheet["feat_spellcasting"][0]["free_casts_max"], {"healing-word": 1})
        self.assertEqual(sheet["feat_spellcasting"][0]["save_dc"], sb["feat_spellcasting"][0]["save_dc"])
        self.assertEqual((sheet["hp"], sheet["ac"], sheet["conditions"]), (7, 18, ["prone"]), "live values from the view")
        self.assertEqual(sheet["resources"]["lay_on_hands"], {"remaining": None, "max": 5})
        self.assertEqual(party_class_info({"class": "classes:cleric", "level": 5, "subclass": "subclasses:life-domain"})["label"],
                         "Cleric 5 (Life Domain)")


if __name__ == "__main__":
    unittest.main()
