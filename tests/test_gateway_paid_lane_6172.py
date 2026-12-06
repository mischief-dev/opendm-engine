"""opendm CoS 6172/6175 (B1, a go-public blocker): the paid lane's own day cap.

A paid-lane tester spends from caps.paid_global_day_usd, counting only the paid lane's spend;
everyone else from caps.global_day_usd, counting everyone else's. So demo spend that reaches the
gateway's global cap never refuses a paid game, and paid spend never uses up the demo's."""

from __future__ import annotations

from tests.test_gateway import GatewayCase

CAPS = {"per_run_usd": 1.0, "per_tester_day_usd": 2.0, "global_day_usd": 3.0, "paid_global_day_usd": 2.5}


class PaidLaneCapTests(GatewayCase):
    config_over = {"caps": CAPS}

    def setUp(self) -> None:
        super().setUp()
        st = self.gw.store
        self.demo = [st.create_tester(f"demo-{i}", start_tokens=0, token_ttl_days=1) for i in range(2)]
        self.paid = st.create_tester("paid", start_tokens=0, token_ttl_days=1)

    def spend(self, tester: str, usd: float) -> None:
        st = self.gw.store
        run_id, _ = st.create_run(tester, "dm", 3600, "h" * 64, game_id="g1")
        st.record_call(run_id, tester, 1000, 100, usd, 200)

    def test_without_a_paid_lane_every_tester_shares_global_day_usd_as_before(self) -> None:
        self.spend(self.demo[0], 1.75)
        self.spend(self.demo[1], 1.0)
        self.assertAlmostEqual(self.gw.broker.daily_headroom(self.paid), 0.25, places=6)

    def test_demo_spend_at_the_global_cap_leaves_the_paid_lane_its_own(self) -> None:
        self.gw.broker.paid_testers = {self.paid}
        self.spend(self.demo[0], 2.0)
        self.spend(self.demo[1], 1.0)  # the demo lane is at its $3 global cap
        self.assertAlmostEqual(self.gw.broker.daily_headroom(self.demo[1]), 0.0, places=6)
        self.assertAlmostEqual(self.gw.broker.daily_headroom(self.paid), 2.0, places=6,
                               msg="the paid tester's own day cap ($2), untouched by the demo")
        self.spend(self.paid, 1.5)
        self.assertAlmostEqual(self.gw.broker.daily_headroom(self.paid), 0.5, places=6)

    def test_paid_spend_counts_toward_the_paid_cap_only(self) -> None:
        second = self.gw.store.create_tester("paid-2", start_tokens=0, token_ttl_days=1)
        self.gw.broker.paid_testers = {self.paid, second}
        self.spend(self.paid, 2.0)
        self.assertAlmostEqual(self.gw.broker.daily_headroom(second), 0.5, places=6,
                               msg="the paid lane's $2.50, shared by its testers")
        self.assertAlmostEqual(self.gw.broker.daily_headroom(self.demo[0]), 2.0, places=6,
                               msg="the demo still has all of its $3 global (its own $2 tester cap binds)")

    def test_the_paid_cap_is_config_and_ordered_like_the_others(self) -> None:
        from srd2024.gateway.config import ConfigError, Caps
        from tests.test_gateway import make_config
        from pathlib import Path

        self.assertEqual(self.gw.config.caps.paid_global_day_usd, 2.5)
        self.assertLessEqual(Caps().paid_global_day_usd, 10.0, "CoS 6175: no default above $10")
        with self.assertRaises(ConfigError):
            make_config(Path(self.tmp.name) / "bad", caps={**CAPS, "paid_global_day_usd": 1.5})  # < per_tester_day
