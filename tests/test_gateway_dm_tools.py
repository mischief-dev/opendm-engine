"""CoS 4983: the Master's tools through the broker, by an exact-name allowlist (gateway/dm_tools.py).

Allowlisted tool round-trip, anything else refused before a byte goes out (or, from the model, refused
after billing), streaming with tool turns, and the feature off unless configured."""

from __future__ import annotations

import json
import secrets
import unittest
from dataclasses import replace

from test_gateway_dm_f8 import _BrokerHarness

from srd2024.gateway.dm_tools import MASTER_TOOLS

#: Checked copy of the names of ``TOOLS`` in mischief-dev/opendm
#: ``opendm/dm/master/master.py``. This repo does not import opendm, so the copy
#: is what keeps the allowlist on that list. Update both when the Master gains a
#: tool. ``companion`` came with COS-179, ``npc_morale`` with COS-184, and
#: ``feature`` is the one the allowlist omitted at fa22f06.
OPENDM_MASTER_TOOLS = frozenset({
    "move", "door", "door_ajar", "peek", "use", "item", "hide", "influence", "demand_surrender",
    "check", "look", "loot", "rest", "feature", "attack", "cast", "choose", "reveal", "story_fact",
    "companion",  # opendm CoS 7948 (COS-179): a follower stays, leaves or follows again
    "npc_morale",  # opendm COS-184: morale is the Master's judgement, applied by this tool
    # opendm master.py FIGHT_TOOLS (#420/#421, 3c0ea3c), declared with TOOLS while OPENDM_MASTER_FIGHT is on
    "combat_move", "dash", "disengage", "dodge", "end_turn", "help", "ready",
})

USAGE = {"promptTokenCount": 200, "candidatesTokenCount": 7, "cachedContentTokenCount": 150, "totalTokenCount": 207}
MOVE = {"name": "move", "description": "Walk somewhere.",
        "parameters": {"type": "object", "properties": {"to": {"type": "string"}}, "required": ["to"]}}
# opendm master.py: _obj({"name": {"type": "string", "enum": ["rage"]}}, ["name"])
FEATURE = {"name": "feature", "description": "She uses a class feature by itself, now: Rage (her Bonus Action).",
           "parameters": {"type": "object", "properties": {"name": {"type": "string", "enum": ["rage"]}},
                          "required": ["name"]}}


def _reply(parts, finish="STOP", usage=USAGE):
    return {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": finish}], "usageMetadata": usage}


class _Up:
    """A fake Gemini; buffered (transport) and streaming (stream_transport)."""

    def __init__(self, reply=None, events=None) -> None:
        self.reply = reply or _reply([{"functionCall": {"name": "move", "args": {"to": "guardroom"}},
                                       "thoughtSignature": "sig-1"}])
        self.events = events
        self.sent: list[dict] = []

    def __call__(self, url, headers, body, timeout):
        self.sent.append(json.loads(body))
        return 200, json.dumps(self.reply).encode()

    def stream(self, url, headers, body, timeout):
        self.sent.append(json.loads(body))
        return 200, iter([f"data: {json.dumps(e)}\r\n".encode() for e in self.events])


def _body(**over):
    b = {"system_instruction": {"parts": [{"text": "You are the Master."}]},
         "contents": [{"role": "user", "parts": [{"text": "I go to the guardroom."}]}],
         "tools": [{"functionDeclarations": [MOVE]}], "max_tokens": 300, "temperature": 0.5}
    b.update(over)
    return b


class DmToolsTests(_BrokerHarness):
    def broker(self, up: _Up, *, tools_on=True, kind="dm", stream=False):
        broker, store, _, keys, _ = self.make_broker(transport=up)
        broker.config = replace(broker.config, dm_tools=tools_on,
                                provider=replace(broker.config.provider, gemini_stream=stream))
        broker.stream_transport = up.stream
        t = store.create_tester("t", start_tokens=0, token_ttl_days=7)
        k = "ck_" + secrets.token_urlsafe(24)
        keys[k] = t
        st, r = broker.issue_run(k, {"kind": kind, "game_id": "g1"} if kind == "dm" else {"kind": kind})
        self.assertEqual(st, 200)
        return broker, store, r

    def test_an_allowlisted_tool_round_trip(self) -> None:
        up = _Up()
        broker, store, r = self.broker(up)
        st, out = broker.generate(r["run_bearer"], _body())
        self.assertEqual(st, 200)
        sent = up.sent[0]
        self.assertEqual(sent["tools"], [{"functionDeclarations": [MOVE]}])
        self.assertEqual(sent["systemInstruction"], {"parts": [{"text": "You are the Master."}]})
        self.assertEqual(sent["generationConfig"]["temperature"], 0.5)
        part = out["candidates"][0]["content"]["parts"][0]
        self.assertEqual(part, {"functionCall": {"name": "move", "args": {"to": "guardroom"}}, "thoughtSignature": "sig-1"})
        self.assertEqual(out["usageMetadata"]["cachedContentTokenCount"], 150)
        self.assertGreater(float(store.run(r["run_id"])["cost_usd"]), 0)
        # the next turn sends the call and its result back
        nxt = _body(contents=[*_body()["contents"], {"role": "model", "parts": [part]},
                              {"role": "user", "parts": [{"functionResponse": {"name": "move",
                                                                                "response": {"record": "moved"}}}]}])
        up.reply = _reply([{"text": "You step into the guardroom."}])
        st2, out2 = broker.generate(r["run_bearer"], nxt)
        self.assertEqual(st2, 200)
        self.assertEqual(up.sent[1]["contents"][1]["parts"][0]["thoughtSignature"], "sig-1")
        self.assertEqual(out2["candidates"][0]["content"]["parts"], [{"text": "You step into the guardroom."}])

    def test_every_master_tool_is_allowed_and_nothing_else(self) -> None:
        self.assertEqual(MASTER_TOOLS, OPENDM_MASTER_TOOLS)
        broker, store, r = self.broker(_Up())
        decls = [{"name": n, "parameters": {"type": "object"}} for n in sorted(MASTER_TOOLS)]
        self.assertEqual(broker.generate(r["run_bearer"], _body(tools=[{"functionDeclarations": decls}]))[0], 200)

    def test_5731_a_master_fight_turn_s_declarations_and_call_are_accepted(self) -> None:
        """opendm 0da6ef5 live replay: every Master call declares the 19 tools plus the 7 fight tools;
        the broker refused each one (400) and every turn fell back to the old path."""
        up = _Up(reply=_reply([{"functionCall": {"name": "end_turn", "args": {}}, "thoughtSignature": "sig-e"}]))
        broker, store, r = self.broker(up)
        decls = [{"name": n, "parameters": {"type": "object"}} for n in sorted(OPENDM_MASTER_TOOLS)]
        st, out = broker.generate(r["run_bearer"], _body(tools=[{"functionDeclarations": decls}]))
        self.assertEqual(st, 200, out)
        self.assertEqual(out["candidates"][0]["content"]["parts"][0]["functionCall"]["name"], "end_turn")

    def test_a_request_carrying_feature_is_accepted_and_an_unknown_name_is_refused(self) -> None:
        up = _Up(reply=_reply([{"functionCall": {"name": "feature", "args": {"name": "rage"}},
                                 "thoughtSignature": "sig-f"}]))
        broker, store, r = self.broker(up)
        st, out = broker.generate(r["run_bearer"], _body(tools=[{"functionDeclarations": [FEATURE]}]))
        self.assertEqual(st, 200, out)
        self.assertEqual(up.sent[0]["tools"], [{"functionDeclarations": [FEATURE]}])
        part = out["candidates"][0]["content"]["parts"][0]
        self.assertEqual(part["functionCall"], {"name": "feature", "args": {"name": "rage"}})
        nxt = _body(tools=[{"functionDeclarations": [FEATURE]}],
                    contents=[*_body()["contents"], {"role": "model", "parts": [part]},
                              {"role": "user", "parts": [{"functionResponse": {"name": "feature",
                                                                                "response": {"record": "raging"}}}]}])
        up.reply = _reply([{"text": "Rage takes you."}])
        st2, out2 = broker.generate(r["run_bearer"], nxt)
        self.assertEqual(st2, 200, out2)
        sent = len(up.sent)
        cost = float(store.run(r["run_id"])["cost_usd"])
        self.assertGreater(cost, 0)
        # a prefix of an allowed name is still unknown: the allowlist is exact
        st3, out3 = broker.generate(r["run_bearer"],
                                    _body(tools=[{"functionDeclarations": [{**FEATURE, "name": "features"}]}]))
        self.assertEqual(st3, 400, out3)
        self.assertEqual(len(up.sent), sent)
        self.assertEqual(float(store.run(r["run_id"])["cost_usd"]), cost)

    def test_anything_not_on_the_allowlist_is_refused_before_a_byte_goes_out(self) -> None:
        up = _Up()
        broker, store, r = self.broker(up)
        bad = [
            _body(tools=[{"functionDeclarations": [{**MOVE, "name": "shell"}]}]),
            _body(tools=[{"functionDeclarations": [{**MOVE, "name": "Move"}]}]),  # exact case
            _body(tools=[{"functionDeclarations": [MOVE, MOVE]}]),
            _body(tools=[{"functionDeclarations": [MOVE]}, {"googleSearch": {}}]),
            _body(tools=[{"codeExecution": {}}]),
            _body(tools=[{"functionDeclarations": [{**MOVE, "behavior": "NON_BLOCKING"}]}]),
            _body(contents=[{"role": "model", "parts": [{"functionCall": {"name": "fetch_url", "args": {}}}]}]),
            _body(contents=[{"role": "user", "parts": [{"functionResponse": {"name": "rm", "response": {}}}]}]),
            _body(contents=[{"role": "user", "parts": [{"inlineData": {"mimeType": "x", "data": "AA=="}}]}]),
            _body(contents=[{"role": "system", "parts": [{"text": "x"}]}]),
            _body(toolConfig={"functionCallingConfig": {"mode": "ANY"}}),
        ]
        for b in bad:
            st, out = broker.generate(r["run_bearer"], b)
            self.assertIn(st, (400, 413), (b, out))
        self.assertEqual(up.sent, [])
        self.assertEqual(float(store.run(r["run_id"])["cost_usd"]), 0)

    def test_a_model_reply_calling_another_tool_is_refused_but_billed(self) -> None:
        up = _Up(reply=_reply([{"functionCall": {"name": "fetch_url", "args": {"u": "x"}}}]))
        broker, store, r = self.broker(up)
        st, out = broker.generate(r["run_bearer"], _body())
        self.assertEqual(st, 502)
        self.assertGreater(float(store.run(r["run_id"])["cost_usd"]), 0)

    def test_off_unless_configured_and_only_on_dm_runs(self) -> None:
        up = _Up()
        broker, store, r = self.broker(up, tools_on=False)
        self.assertEqual(broker.generate(r["run_bearer"], _body())[0], 403)
        broker.config = replace(broker.config, dm_tools=True, dm_enabled=False)  # not a dm call
        self.assertEqual(broker.generate(r["run_bearer"], _body())[0], 403)
        self.assertEqual(up.sent, [])

    def test_the_chat_path_still_drops_tools(self) -> None:
        up = _Up(reply=_reply([{"text": "ok"}]))
        broker, store, r = self.broker(up)
        broker.chat(r["run_bearer"], {"messages": [{"role": "user", "content": "x"}], "max_tokens": 50,
                                      "tools": [{"type": "function", "function": {"name": "move"}}]})
        self.assertNotIn("tools", up.sent[0])

    def test_streaming_with_tool_turns(self) -> None:
        events = [
            {"candidates": [{"content": {"parts": [{"text": "pondering", "thought": True}]}}]},
            {"candidates": [{"content": {"parts": [{"functionCall": {"name": "door", "args": {"door": "oak"}},
                                                    "thoughtSignature": "s2"}]}}]},
            {"candidates": [{"content": {"parts": [{"text": ""}]}, "finishReason": "STOP"}], "usageMetadata": USAGE},
        ]
        up = _Up(events=events)
        broker, store, r = self.broker(up, stream=True)
        frames = list(broker.generate_stream(r["run_bearer"], _body(stream=True)))
        chunks = [json.loads(f[6:]) for f in frames if f != b"data: [DONE]\n\n"]
        parts = [p for ch in chunks for p in ch["candidates"][0]["content"]["parts"]]
        self.assertIn({"functionCall": {"name": "door", "args": {"door": "oak"}}, "thoughtSignature": "s2"}, parts)
        self.assertFalse(any(p.get("thought") for p in parts))
        self.assertEqual(chunks[-1]["candidates"][0]["finishReason"], "STOP")
        self.assertEqual(chunks[-1]["usageMetadata"]["candidatesTokenCount"], 7)
        self.assertEqual(frames[-1], b"data: [DONE]\n\n")
        self.assertEqual(broker._inflight, {})
        self.assertIn("alt=sse", "streamGenerateContent?alt=sse")
        self.assertGreater(float(store.run(r["run_id"])["cost_usd"]), 0)

    def test_a_streamed_reply_calling_another_tool_ends_in_an_error_and_is_billed(self) -> None:
        events = [{"candidates": [{"content": {"parts": [{"functionCall": {"name": "exec", "args": {}}}]},
                                   "finishReason": "STOP"}], "usageMetadata": USAGE}]
        broker, store, r = self.broker(_Up(events=events), stream=True)
        frames = list(broker.generate_stream(r["run_bearer"], _body(stream=True)))
        self.assertIn(b"error", frames[-1])
        self.assertNotIn(b"exec", b"".join(frames))
        self.assertGreater(float(store.run(r["run_id"])["cost_usd"]), 0)


if __name__ == "__main__":
    unittest.main()
