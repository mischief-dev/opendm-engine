"""CoS 4972 (b): the broker passes a reply's text to the child as it arrives.

Same checks and same billing as a buffered call (cost settled from the final usage); tools are still
dropped (#182); a stream that breaks off is charged the reservation."""

from __future__ import annotations

import json
import secrets
import unittest
from dataclasses import replace

from test_gateway_dm_f8 import _BrokerHarness

USAGE = {"promptTokenCount": 100, "candidatesTokenCount": 3, "totalTokenCount": 103}
EVENTS = [
    {"candidates": [{"content": {"parts": [{"text": "thinking...", "thought": True}]}}]},
    {"candidates": [{"content": {"parts": [{"text": "You walk "}]}}]},
    {"candidates": [{"content": {"parts": [{"text": "in."}]}, "finishReason": "STOP"}], "usageMetadata": USAGE},
]


def _lines(events):
    return [f"data: {json.dumps(e)}\r\n".encode() for e in events]


class _Upstream:
    """A fake streaming Gemini: records what it was sent and how far the child had read."""

    def __init__(self, events=EVENTS, break_after: int | None = None, status: int = 200) -> None:
        self.events, self.break_after, self.status = events, break_after, status
        self.sent: dict | None = None
        self.url = ""
        self.pulled = 0

    def __call__(self, url, headers, body, timeout):
        self.url, self.sent = url, json.loads(body)

        def gen():
            for i, line in enumerate(_lines(self.events)):
                if self.break_after is not None and i >= self.break_after:
                    raise OSError("connection reset")
                self.pulled = i + 1
                yield line

        return self.status, gen()


def _chunks(frames: list[bytes]) -> list[dict]:
    out = []
    for f in frames:
        body = f.decode().removeprefix("data: ").strip()
        out.append(body if body == "[DONE]" else json.loads(body))
    return out


class BrokerStreamTests(_BrokerHarness):
    def broker(self, upstream: _Upstream, *, stream: bool = True):
        broker, store, _, keys, _ = self.make_broker()
        broker.config = replace(broker.config, provider=replace(broker.config.provider, gemini_stream=stream))
        broker.stream_transport = upstream
        t = store.create_tester("t", start_tokens=0, token_ttl_days=7)
        k = "ck_" + secrets.token_urlsafe(24)
        keys[k] = t
        st, r = broker.issue_run(k, {"kind": "dm", "game_id": "g1"})
        self.assertEqual(st, 200)
        return broker, store, r

    def body(self, **extra):
        return {"messages": [{"role": "user", "content": "go in"}], "max_tokens": 200, "stream": True, **extra}

    def test_text_reaches_the_child_before_the_provider_has_finished(self) -> None:
        up = _Upstream()
        broker, store, r = self.broker(up)
        it = broker.chat_stream(r["run_bearer"], self.body())
        first = _chunks([next(it)])[0]
        self.assertEqual(first["choices"][0]["delta"]["content"], "You walk ")  # the thought part never shows
        self.assertLess(up.pulled, len(EVENTS))  # the provider's last event hasn't been read yet
        rest = _chunks(list(it))
        self.assertEqual(rest[0]["choices"][0]["delta"]["content"], "in.")
        self.assertEqual(rest[1]["choices"][0]["finish_reason"], "stop")
        self.assertEqual(rest[1]["usage"]["completion_tokens"], 3)
        self.assertEqual(rest[-1], "[DONE]")
        self.assertIn("alt=sse", up.url)

    def test_billing_is_the_buffered_calls(self) -> None:
        up = _Upstream()
        broker, store, r = self.broker(up)
        list(broker.chat_stream(r["run_bearer"], self.body()))
        streamed = float(store.run(r["run_id"])["cost_usd"])
        self.assertGreater(streamed, 0)
        self.assertEqual(broker._inflight, {})  # the reservation was released
        expected = broker._parse_upstream(b"".join(_lines(EVENTS)))[1][3]
        self.assertAlmostEqual(streamed, expected, places=9)

    def test_tools_are_still_dropped(self) -> None:
        up = _Upstream()
        broker, store, r = self.broker(up)
        list(broker.chat_stream(r["run_bearer"], self.body(
            tools=[{"type": "function", "function": {"name": "move", "parameters": {"type": "object"}}}])))
        self.assertNotIn("tools", up.sent)
        self.assertEqual(set(up.sent), {"contents", "generationConfig"})

    def test_a_stream_that_breaks_off_is_charged_the_reservation(self) -> None:
        up = _Upstream(break_after=2)
        broker, store, r = self.broker(up)
        frames = _chunks(list(broker.chat_stream(r["run_bearer"], self.body())))
        self.assertIn("error", frames[-1])
        self.assertGreater(float(store.run(r["run_id"])["cost_usd"]), 0)
        self.assertEqual(broker._inflight, {})

    def test_a_child_that_goes_away_still_settles(self) -> None:
        up = _Upstream()
        broker, store, r = self.broker(up)
        it = broker.chat_stream(r["run_bearer"], self.body())
        next(it)
        it.close()
        self.assertEqual(broker._inflight, {})
        self.assertGreater(float(store.run(r["run_id"])["cost_usd"]), 0)

    def test_checks_come_first_and_errors_are_plain_replies(self) -> None:
        broker, store, r = self.broker(_Upstream())
        self.assertEqual(broker.chat_stream("nope", self.body())[0], 401)
        bad = _Upstream(status=500)
        broker.stream_transport = bad
        status, out = broker.chat_stream(r["run_bearer"], self.body())
        self.assertEqual((status, out["upstream_status"]), (502, 500))
        self.assertEqual(broker._inflight, {})

    def test_without_provider_streaming_the_reply_is_one_chunk(self) -> None:
        broker, store, r = self.broker(_Upstream(), stream=False)
        frames = _chunks(list(broker.chat_stream(r["run_bearer"], self.body())))
        self.assertEqual(frames[-1], "[DONE]")
        self.assertIn("content", frames[0]["choices"][0]["delta"])


if __name__ == "__main__":
    unittest.main()


class BrokerStreamRouteTests(unittest.TestCase):
    """The broker's HTTP listener routes ``"stream": true`` to chat_stream and writes SSE as it comes."""

    def test_the_route_streams_and_closes_the_stream(self) -> None:
        import http.client
        import tempfile
        from pathlib import Path

        from test_gateway import API_KEY, Clock, FakeProvider, make_config

        from srd2024.gateway.server import Gateway

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        gw = Gateway(make_config(Path(tmp.name) / "gw"), transport=FakeProvider(), api_key=API_KEY, clock=Clock())
        gw.access_log = lambda line: None
        gw.start()
        self.addCleanup(gw.shutdown)
        closed = []

        class _Frames:
            def __init__(self) -> None:
                self._it = iter([b"data: {\"a\": 1}\n\n", b"data: [DONE]\n\n"])

            def __iter__(self):
                return self

            def __next__(self):
                return next(self._it)

            def close(self) -> None:
                closed.append(True)

        seen = {}

        def fake_stream(auth, body):
            seen["auth"], seen["body"] = auth, body
            return _Frames()

        gw.broker.chat_stream = fake_stream
        port = gw.broker_server.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        body = json.dumps({"messages": [{"role": "user", "content": "x"}], "stream": True}).encode()
        conn.request("POST", "/broker/v1/chat/completions", body=body,
                     headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json",
                              "Authorization": "Bearer " + "r" * 43})
        resp = conn.getresponse()
        self.assertEqual((resp.status, resp.getheader("Content-Type")), (200, "text/event-stream"))
        self.assertEqual(resp.read(), b"data: {\"a\": 1}\n\ndata: [DONE]\n\n")
        conn.close()
        self.assertEqual(seen["auth"], "r" * 43)
        self.assertEqual(closed, [True])
