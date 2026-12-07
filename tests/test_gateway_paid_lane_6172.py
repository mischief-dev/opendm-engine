"""opendm CoS 6172/6179 (B1, a go-public blocker): the paid lane's caps in the broker.

Patrick (Dec 6): no server-wide day cap may refuse a paying customer. A paid-lane tester has no day
cap at all, neither caps.per_tester_day_usd (one tester serves every paying customer) nor
caps.global_day_usd; a paying customer is bounded by their runs a month, their turns and
caps.per_run_usd, which still binds. Paid spend never counts toward the demo's global day cap, and
the demo's caps are otherwise unchanged. The kill switch stops paid calls like every other."""

from __future__ import annotations

import dataclasses
import math

from srd2024.gateway.config import Caps
from tests.test_gateway import GatewayCase

CAPS = {"per_run_usd": 1.0, "per_tester_day_usd": 2.0, "global_day_usd": 3.0}
BODY = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 64}


class PaidLaneCapTests(GatewayCase):
    config_over = {"caps": CAPS}

    def setUp(self) -> None:
        super().setUp()
        st = self.gw.store
        self.demo = [st.create_tester(f"demo-{i}", start_tokens=0, token_ttl_days=1) for i in range(2)]
        self.paid = st.create_tester("paid", start_tokens=0, token_ttl_days=1)

    def spend(self, tester: str, usd: float) -> None:
        """A finished run that spent ``usd`` today."""
        st = self.gw.store
        run_id, _ = st.create_run(tester, "encounter", 3600, "h" * 64)
        st.record_call(run_id, tester, 1000, 100, usd, 200)
        st.end_run(run_id, "done")

    def admit(self, tester: str, spent: float = 0.0):
        """The broker's pre-call checks for a new run of ``tester`` that has spent ``spent``."""
        st = self.gw.store
        run_id, bearer = st.create_run(tester, "encounter", 3600, ("p" if tester == self.paid else "d") * 64)
        if spent:
            st.record_call(run_id, tester, 1000, 100, spent, 200)
        err, call = self.gw.broker._admit(bearer, BODY)
        if call is not None:
            self.gw.broker._release(call)
        return err

    def test_without_a_paid_lane_every_tester_shares_both_day_caps_as_before(self) -> None:
        self.spend(self.demo[0], 1.75)
        self.spend(self.demo[1], 1.0)
        self.assertAlmostEqual(self.gw.broker.daily_headroom(self.paid), 0.25, places=6)

    def test_no_day_cap_refuses_the_paid_lane(self) -> None:
        self.gw.broker.paid_testers = {self.paid}
        self.spend(self.demo[0], 2.0)
        self.spend(self.demo[1], 1.0)  # the demo is at its $3 global day cap
        self.assertAlmostEqual(self.gw.broker.daily_headroom(self.demo[1]), 0.0, places=6)
        self.assertEqual(self.admit(self.demo[1])[1]["reason"], "cap_reached", "the demo's caps stand")
        for _ in range(5):
            self.spend(self.paid, 0.9)  # $4.50 today: past per_tester_day ($2) and global_day ($3)
        self.assertEqual(self.gw.broker.daily_headroom(self.paid), math.inf)
        self.assertIsNone(self.admit(self.paid), "a paying customer's call goes out")

    def test_per_run_usd_still_binds_a_paid_run(self) -> None:
        self.gw.broker.paid_testers = {self.paid}
        err = self.admit(self.paid, spent=1.0)
        self.assertEqual((err[0], err[1]["cap"]), (402, "run"))

    def test_paid_spend_never_counts_toward_the_demo(self) -> None:
        self.gw.broker.paid_testers = {self.paid}
        self.spend(self.paid, 50.0)
        self.spend(self.demo[0], 0.5)
        self.assertAlmostEqual(self.gw.broker.daily_headroom(self.demo[1]), 2.0, places=6,
                               msg="the demo's own $2 tester cap binds; its $3 global has $2.50 left")
        self.spend(self.demo[1], 1.75)
        self.assertAlmostEqual(self.gw.broker.daily_headroom(self.demo[1]), 0.25, places=6)

    def test_the_kill_switch_stops_the_paid_lane(self) -> None:
        self.gw.broker.paid_testers = {self.paid}
        self.config.effective_kill_file.touch()
        self.assertEqual(self.admit(self.paid), (503, {"error": "Paused."}))
        self.gw.set_kill(False)
        self.assertIsNone(self.admit(self.paid))

    def test_there_is_no_paid_day_cap_to_set(self) -> None:
        self.assertEqual(dataclasses.astuple(Caps()), (1.0, 2.0, 25.0), "the demo's three caps, as before")
