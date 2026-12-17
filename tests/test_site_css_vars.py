"""engine.opendm.dev's own stylesheets use only the variables the explorer's styles.css defines.

An undefined var() silently drops the declaration: the "Browse the N cards" button was white text on
the page background because --accent was never defined (opendm CoS 7321, Agy 7310).
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFINED = set(re.findall(r"(--[a-z0-9-]+)\s*:", (ROOT / "web" / "styles.css").read_text(encoding="utf-8")))


class SiteCssVarsTests(unittest.TestCase):
    def test_site_stylesheets_use_only_defined_variables(self) -> None:
        for css in ("landing.css", "cards.css"):
            text = (ROOT / "site" / css).read_text(encoding="utf-8")
            own = set(re.findall(r"(--[a-z0-9-]+)\s*:", text))
            used = set(re.findall(r"var\((--[a-z0-9-]+)\s*\)", text))  # a var() with a fallback is fine
            with self.subTest(css=css):
                self.assertEqual(sorted(used - DEFINED - own), [])

    def test_primary_button_uses_the_on_primary_pair(self) -> None:
        text = (ROOT / "site" / "landing.css").read_text(encoding="utf-8")
        rule = re.search(r"\.landing-btn-primary\{([^}]*)\}", text).group(1)
        self.assertIn("background:var(--primary)", rule)
        self.assertIn("color:var(--on-primary)", rule)


if __name__ == "__main__":
    unittest.main()
