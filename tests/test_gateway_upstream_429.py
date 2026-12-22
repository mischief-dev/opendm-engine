"""opendm CoS 7305 ('DM hit a snag' on prod): the provider's 429 reaches the child as a 429.

The demo key's project ran out of gemini-4-neon quota. The broker turned each 429 into a 502, so the
child's client called it a server error, retried three times (~5.6 s) and the player saw 'the DM hit a
snag'. Now a 429 is passed on as 429 with only the provider's quota detail (which quota; when to retry),
so the client treats it as a quota error at once. Every other failure is still a 502."""

from __future__ import annotations

import json
import secrets
import unittest
from dataclasses import replace

from srd2024.gateway.broker import _quota_details, _upstream_error

from test_gateway_broker_stream import _Upstream
from test_gateway_dm_f8 import _BrokerHarness
from test_gateway_dm_tools import _body as _master_body

KEY = "AIzaSyFAKEFAKEFAKEFAKEFAKEFAKEFAKE123"
QUOTA_BODY = json.dumps({"error": {
    "code": 429, "status": "RESOURCE_EXHAUSTED",
    "message": f"Quota exceeded for key {KEY} at https://generativelanguage.googleapis.com/x",
    "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
         "violations": [{"quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
                         "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
                         "quotaDimensions": {"model": "gemini-4-neon", "key": KEY}}]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "37s"},
        {"@type": "type.googleapis.com/google.rpc.Help", "links": [{"url": "https://ai.google.dev/" + KEY}]},
    ]}}).encode()


class _Buffered:
    def __init__(self, status: int, body: bytes) -> None:
        self.status, self.body = status, body

    def __call__(self, url, headers, body, timeout):
        return self.status, self.body


class _ErrorStream(_Upstream):
    def __init__(self, status: int, body: bytes) -> None:
        super().__init__(status=status)
        self.body = body

    def __call__(self, url, headers, body, timeout):
        return self.status, iter([self.body])


class UpstreamQuotaTests(_BrokerHarness):
    def broker(self, upstream, *, stream: bool = True, tools: bool = False):
        broker, store, _, keys, _ = self.make_broker()
        broker.config = replace(broker.config, dm_tools=tools or broker.config.dm_tools,
                                provider=replace(broker.config.provider, gemini_stream=stream))
        broker.stream_transport = upstream
        t = store.create_tester("t", start_tokens=0, token_ttl_days=7)
        k = "ck_" + secrets.token_urlsafe(24)
        keys[k] = t
        st, r = broker.issue_run(k, {"kind": "dm", "game_id": "g1"})
        self.assertEqual(st, 200)
        return broker, store, r

    def body(self, **extra):
        return {"messages": [{"role": "user", "content": "go in"}], "max_tokens": 200, "stream": True, **extra}

    def _check(self, status: int, out: dict) -> None:
        self.assertEqual(status, 429)
        self.assertEqual(out["upstream_status"], 429)
        text = json.dumps(out)
        self.assertNotIn(KEY, text)  # nothing from the body but the two quota fields
        self.assertNotIn("googleapis.com/x", text)
        self.assertNotIn("Help", text)
        details = out["error"]["details"]
        self.assertEqual(details[0]["violations"][0]["quotaId"], "GenerateRequestsPerDayPerProjectPerModel-FreeTier")
        self.assertNotIn("quotaDimensions", details[0]["violations"][0])
        self.assertEqual(details[1], {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "37s"})

    def test_buffered_chat_passes_429_on(self) -> None:
        broker, store, r = self.broker(_Upstream(), stream=False)
        broker.transport = _Buffered(429, QUOTA_BODY)
        status, out = broker.chat(r["run_bearer"], {**self.body(), "stream": False})
        self._check(status, out)
        self.assertEqual(broker._inflight, {})

    def test_streamed_chat_passes_429_on(self) -> None:
        broker, store, r = self.broker(_ErrorStream(429, QUOTA_BODY))
        status, out = broker.chat_stream(r["run_bearer"], self.body())
        self._check(status, out)
        self.assertEqual(broker._inflight, {})

    def test_the_masters_turn_passes_429_on_buffered_and_streamed(self) -> None:
        broker, store, r = self.broker(_ErrorStream(429, QUOTA_BODY), stream=False, tools=True)
        broker.transport = _Buffered(429, QUOTA_BODY)
        self._check(*broker.generate(r["run_bearer"], _master_body()))
        broker, store, r = self.broker(_ErrorStream(429, QUOTA_BODY), stream=True, tools=True)
        self._check(*broker.generate_stream(r["run_bearer"], _master_body(stream=True)))
        self.assertEqual(broker._inflight, {})

    def test_other_errors_stay_502(self) -> None:
        broker, store, r = self.broker(_ErrorStream(503, b'{"error": {"code": 503}}'))
        status, out = broker.chat_stream(r["run_bearer"], self.body())
        self.assertEqual((status, out["upstream_status"]), (502, 503))
        broker.transport = _Buffered(500, b"")
        status, out = broker.chat(r["run_bearer"], {**self.body(), "stream": False})
        self.assertEqual((status, out["upstream_status"]), (502, 500))


CAP_BODY = json.dumps({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                                  "message": "this adventure's AI budget is used up"},
                       "reason": "cap_reached"}).encode()


class BudgetCapTests(_BrokerHarness):
    """opendm CoS 8033: the Worker's egress says a paid game's AI budget is spent with a 429 and a
    top-level ``reason: cap_reached``. The child must get that word, or it reads an unstated quota."""

    broker = UpstreamQuotaTests.broker
    body = UpstreamQuotaTests.body

    def _cap(self, status: int, out: dict) -> None:
        self.assertEqual((status, out["upstream_status"], out.get("reason")), (429, 429, "cap_reached"))
        self.assertEqual(out["error"]["message"], "AI budget reached.")
        self.assertNotIn("adventure", json.dumps(out))  # still nothing else from the body

    def test_buffered_and_streamed_chat_pass_the_cap_on(self) -> None:
        broker, store, r = self.broker(_Upstream(), stream=False)
        broker.transport = _Buffered(429, CAP_BODY)
        self._cap(*broker.chat(r["run_bearer"], {**self.body(), "stream": False}))
        broker, store, r = self.broker(_ErrorStream(429, CAP_BODY))
        self._cap(*broker.chat_stream(r["run_bearer"], self.body()))

    def test_the_masters_turn_passes_the_cap_on_buffered_and_streamed(self) -> None:
        broker, store, r = self.broker(_ErrorStream(429, CAP_BODY), stream=False, tools=True)
        broker.transport = _Buffered(429, CAP_BODY)
        self._cap(*broker.generate(r["run_bearer"], _master_body()))
        broker, store, r = self.broker(_ErrorStream(429, CAP_BODY), stream=True, tools=True)
        self._cap(*broker.generate_stream(r["run_bearer"], _master_body(stream=True)))

    def test_a_provider_429_has_no_reason(self) -> None:
        self.assertNotIn("reason", _upstream_error(429, QUOTA_BODY)[1])
        nested = json.dumps({"error": {"code": 429, "reason": "cap_reached"}}).encode()
        self.assertNotIn("reason", _upstream_error(429, nested)[1])  # only the top level counts
        self.assertNotIn("reason", _upstream_error(503, CAP_BODY)[1])  # and only on a 429


class QuotaDetailTests(unittest.TestCase):
    def test_bad_shapes_are_dropped(self) -> None:
        self.assertEqual(_quota_details(b""), [])
        self.assertEqual(_quota_details(b"not json"), [])
        self.assertEqual(_quota_details(b'{"error": "x"}'), [])
        odd = json.dumps({"error": {"details": [
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "soon; " + KEY},
            {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{"quotaId": "a b <script>"}]},
        ]}}).encode()
        self.assertEqual(_quota_details(odd), [])

    def test_a_429_without_detail_is_still_a_429(self) -> None:
        status, out = _upstream_error(429, b"")
        self.assertEqual((status, out["error"]["details"]), (429, []))
        self.assertEqual(_upstream_error(599)[0], 502)


if __name__ == "__main__":
    unittest.main()
