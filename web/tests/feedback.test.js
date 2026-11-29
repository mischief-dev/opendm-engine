// #181: hosted-playtest feedback panel model, plus the token-optional API helpers used behind the gateway.
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  MIN_TEXT_CHARS,
  RATING_KEYS,
  feedbackPayload,
  feedbackProblems,
  gatewayNote,
  validatePending,
  wantsFeedbackCheck,
} from "../tabletop/feedback-model.js";
import { authHeaders, credentialsFor } from "../tabletop/tabletop-model.js";

const RID = `r_${"A".repeat(22)}`;
const Q = { id: "q_0123456789abcdef", text: "Round 2: Goblin A attacked Bram. Was that a good call?" };
const TEXT = "The goblins flanked well and the wizard's spell made sense, but the map was hard to read at first.";

test("behind the gateway the page sends no token but does send the routing cookie", () => {
  assert.deepEqual(authHeaders("abc"), { Authorization: "Bearer abc" });
  assert.deepEqual(authHeaders(null), {});
  assert.equal(credentialsFor("abc"), "omit");
  assert.equal(credentialsFor(null), "same-origin");
});

test("pending feedback is validated strictly", () => {
  const ok = validatePending({ locked: true, run_id: RID, tokens: 1, question: Q });
  assert.equal(ok.ok, true);
  assert.deepEqual(ok.pending, { locked: true, runId: RID, tokens: 1, question: Q });
  assert.equal(validatePending({ locked: false, run_id: null, tokens: 2, question: null }).ok, true);
  for (const bad of [
    null,
    [],
    { locked: "yes" },
    { locked: true, run_id: null },
    { locked: true, run_id: "r_../x" },
    { locked: true, run_id: RID, tokens: -1 },
    { locked: true, run_id: RID, question: { id: "nope", text: "t" } },
    { locked: true, run_id: RID, question: { id: Q.id, text: "x".repeat(601) } },
    { locked: true, run_id: RID, question: { id: Q.id, text: "  " } },
  ]) {
    assert.equal(validatePending(bad).ok, false, JSON.stringify(bad));
  }
});

test("a draft needs 3 ratings, 80+ characters of text and an answer", () => {
  const full = { ratings: { fun: 4, clarity: 3, ai_quality: 5 }, text: TEXT, answer: "Yes, it went for the wounded PC." };
  assert.deepEqual(feedbackProblems(full, Q), []);
  assert.deepEqual(feedbackProblems({ ...full, answer: "" }, null), []);
  assert.equal(feedbackProblems({ ...full, ratings: { fun: 4, clarity: null, ai_quality: 9 } }, Q).length, 2);
  assert.match(feedbackProblems({ ...full, text: "short" }, Q)[0], new RegExp(`${MIN_TEXT_CHARS} characters`));
  assert.match(feedbackProblems({ ...full, text: "x".repeat(90) }, Q)[0], /words/);
  assert.match(feedbackProblems({ ...full, answer: "ok" }, Q)[0], /Answer the question/);
});

test("the payload matches the gateway contract", () => {
  const draft = { ratings: { fun: 4, clarity: 3, ai_quality: 5 }, text: TEXT, answer: "Yes, it went for the wounded PC." };
  assert.deepEqual(feedbackPayload(draft, { runId: RID, question: Q }), {
    run_id: RID,
    ratings: { fun: 4, clarity: 3, ai_quality: 5 },
    text: TEXT,
    answer: { question_id: Q.id, text: draft.answer },
  });
  assert.equal("answer" in feedbackPayload(draft, { runId: RID, question: null }), false);
  assert.deepEqual(RATING_KEYS, ["fun", "clarity", "ai_quality"]);
});

test("gateway refusals become a lock, slow-down or paused note", () => {
  assert.equal(gatewayNote(402, "feedback_required").kind, "lock");
  assert.match(gatewayNote(402, "feedback_required").text, /feedback/);
  assert.match(gatewayNote(402, "cap_reached").text, /budget/);
  assert.match(gatewayNote(402, undefined).text, /no AI runs/);
  assert.equal(gatewayNote(429).kind, "slow");
  assert.equal(gatewayNote(503).kind, "paused");
  assert.equal(gatewayNote(200), null);
  assert.equal(gatewayNote(500), null);
});

test("the panel only checks behind the gateway, between runs", () => {
  assert.equal(wantsFeedbackCheck({ status: "finished", gateway: { lock: null } }), true);
  assert.equal(wantsFeedbackCheck({ status: "builder", gateway: { lock: null } }), true);
  assert.equal(wantsFeedbackCheck({ status: "awaiting_input", gateway: { lock: null } }), false);
  assert.equal(wantsFeedbackCheck({ status: "finished", gateway: null }), false);
  assert.equal(wantsFeedbackCheck(null), false);
});
