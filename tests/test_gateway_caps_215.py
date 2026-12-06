"""#215: the per-run AI spend cap is $1.00. Only that value changed: the daily caps are the same."""

from __future__ import annotations

import dataclasses
import unittest
from pathlib import Path

from srd2024.gateway.config import Caps, load_config
from tests.helpers import REPO_ROOT
from tests.test_gateway import GatewayCase, make_config


class TestCapValues(unittest.TestCase):
    def test_defaults(self) -> None:
        self.assertEqual(dataclasses.astuple(Caps())[:3], (1.0, 2.0, 25.0))
        # opendm CoS 6172/6175: the paid lane's own day cap, no more than $10 until Patrick names it
        self.assertLessEqual(Caps().paid_global_day_usd, 10.0)

    def test_omitted_caps_take_the_defaults(self) -> None:
        cfg = make_config(Path("/tmp/caps215"), caps=None)  # no "caps" in the raw config
        self.assertEqual(dataclasses.astuple(cfg.caps)[:3], (1.0, 2.0, 25.0))

    def test_example_configs_raise_only_the_per_run_cap(self) -> None:
        main = load_config(REPO_ROOT / "docs" / "gateway.example.json").caps
        sprite = load_config(REPO_ROOT / "docs" / "gateway.sprite.example.json").caps
        self.assertEqual(dataclasses.astuple(main)[:3], (1.0, 2.0, 25.0))
        self.assertEqual(dataclasses.astuple(sprite)[:3], (1.0, 2.0, 2.0), "calibration starts the day cap at $2")

    def test_docs_no_longer_quote_the_old_cap(self) -> None:
        for rel in ("docs/hosting.md", "docs/adr/0003-playtest-gateway-threat-model.md", "skills/srd-2024/SKILL.md"):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            with self.subTest(rel):
                self.assertNotRegex(text, r"\$0\.50 per run|\$0\.50 per-run|per-run \(\$0\.50\)")


class TestPerRunCapAtOneDollar(GatewayCase):
    config_over = {"caps": dataclasses.asdict(Caps())}

    def test_a_run_can_pass_fifty_cents_and_stops_at_one_dollar(self) -> None:
        cookie = self.join("alice")
        # Each call reserves about $0.113 (25k prompt tokens at $3/M + 2,560 output tokens at $15/M) and settles
        # about the same, so the old cap stopped a run after 4 calls; $1.00 allows 8.
        self.provider.usage = {"prompt_tokens": 25000, "completion_tokens": 2560, "total_tokens": 27560}
        out = self.ai_run(cookie, calls=20, prompt_chars=50000)
        self.assertEqual(out["statuses"][-1], 402)
        cost = float(self.gw.store.run(out["run"]["run_id"])["cost_usd"])
        self.assertGreater(cost, 0.5, "more than the old $0.50 cap")
        self.assertLessEqual(cost, 1.0)
        self.assertEqual(self.gw.config.caps.per_tester_day_usd, 2.0)


if __name__ == "__main__":
    unittest.main()
