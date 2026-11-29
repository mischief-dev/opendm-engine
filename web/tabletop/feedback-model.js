/**
 * Hosted-playtest feedback: the pure model behind the feedback panel (#181).
 *
 * The panel only appears behind the playtest gateway, which reports it through `state.gateway`. After an AI-seat
 * run, the next AI run stays locked until the tester shares feedback on this one. That feedback is 3 ratings,
 * 80+ characters of free text, and an answer to one question about a real decision in the run. The gateway serves
 * `GET /gw/feedback/pending` and accepts `POST /gw/feedback`. It does the binding validation itself (with
 * srd2024.arena.playtest_feedback), so these checks are only for quick feedback in the page.
 */

export const RATING_KEYS = Object.freeze(["fun", "clarity", "ai_quality"]);
export const RATING_LABELS = Object.freeze({
  fun: "How fun was this run?",
  clarity: "How clear was what was going on?",
  ai_quality: "How well did the AI play?",
});
export const MIN_TEXT_CHARS = 80;
export const MAX_TEXT_CHARS = 4000;
export const MIN_TEXT_WORDS = 8;
export const MIN_ANSWER_CHARS = 20;
export const MAX_ANSWER_CHARS = 2000;

const RUN_ID_RE = /^r_[A-Za-z0-9_-]{22}$/;
const QUESTION_ID_RE = /^q_[0-9a-f]{16}$/;
const MAX_QUESTION_CHARS = 600;

const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const isInt = (v) => Number.isInteger(v);

/**
 * Validate a `GET /gw/feedback/pending` body. Anything unexpected means no panel.
 * @param {unknown} raw
 * @returns {{ ok: true, pending: { locked: boolean, runId: string | null, tokens: number | null, question: { id: string, text: string } | null } } | { ok: false, error: string }}
 */
export function validatePending(raw) {
  if (!isObj(raw) || typeof raw.locked !== "boolean") return { ok: false, error: "pending feedback is malformed." };
  const runId = raw.run_id == null ? null : raw.run_id;
  if (runId !== null && (typeof runId !== "string" || !RUN_ID_RE.test(runId))) return { ok: false, error: "run_id is malformed." };
  if (raw.locked && runId === null) return { ok: false, error: "a locked run needs a run_id." };
  const tokens = raw.tokens == null ? null : raw.tokens;
  if (tokens !== null && (!isInt(tokens) || tokens < 0 || tokens > 99)) return { ok: false, error: "tokens is malformed." };
  let question = null;
  if (raw.question != null) {
    const q = raw.question;
    if (!isObj(q) || typeof q.id !== "string" || !QUESTION_ID_RE.test(q.id) || typeof q.text !== "string" || !q.text.trim() || q.text.length > MAX_QUESTION_CHARS) {
      return { ok: false, error: "question is malformed." };
    }
    question = { id: q.id, text: q.text };
  }
  return { ok: true, pending: { locked: raw.locked, runId, tokens, question } };
}

/**
 * Problems with a draft before it's sent; empty means it can go.
 * @param {{ ratings: Record<string, number | null>, text: string, answer: string }} draft
 * @param {{ id: string } | null} question
 * @returns {string[]}
 */
export function feedbackProblems(draft, question) {
  const out = [];
  for (const key of RATING_KEYS) {
    const v = draft.ratings[key];
    if (!isInt(v) || v < 1 || v > 5) out.push(`Pick a rating from 1 to 5 for “${RATING_LABELS[key]}”`);
  }
  const text = String(draft.text || "");
  const n = text.trim().length;
  if (n < MIN_TEXT_CHARS) out.push(`Write at least ${MIN_TEXT_CHARS} characters about the run (${n} so far).`);
  else if (text.length > MAX_TEXT_CHARS) out.push(`Keep it under ${MAX_TEXT_CHARS} characters.`);
  else if (text.trim().split(/\s+/).length < MIN_TEXT_WORDS) out.push(`Use at least ${MIN_TEXT_WORDS} words.`);
  if (question) {
    const a = String(draft.answer || "").trim().length;
    if (a < MIN_ANSWER_CHARS) out.push(`Answer the question in at least ${MIN_ANSWER_CHARS} characters (${a} so far).`);
    else if (String(draft.answer).length > MAX_ANSWER_CHARS) out.push(`Keep the answer under ${MAX_ANSWER_CHARS} characters.`);
  }
  return out;
}

/**
 * The `POST /gw/feedback` body for a draft.
 * @param {{ ratings: Record<string, number | null>, text: string, answer: string }} draft
 * @param {{ runId: string, question: { id: string } | null }} pending
 */
export function feedbackPayload(draft, pending) {
  const body = {
    run_id: pending.runId,
    ratings: Object.fromEntries(RATING_KEYS.map((k) => [k, draft.ratings[k]])),
    text: String(draft.text),
  };
  if (pending.question) body.answer = { question_id: pending.question.id, text: String(draft.answer) };
  return body;
}

/**
 * A short note for a gateway refusal, or null when the status is not one.
 * 402 locks the next AI run, 429 asks the tester to slow down, and 503 means the playtest is paused.
 * @param {number} status
 * @param {string | null | undefined} reason
 * @returns {{ kind: "lock" | "slow" | "paused", text: string } | null}
 */
export function gatewayNote(status, reason) {
  if (status === 402) {
    if (reason === "feedback_required") return { kind: "lock", text: "Share feedback on your last AI run to unlock the next one." };
    if (reason === "cap_reached") return { kind: "lock", text: "Today's AI budget is used up. Offline play is still open." };
    return { kind: "lock", text: "You have no AI runs left for now. Offline play is still open." };
  }
  if (status === 429) return { kind: "slow", text: "Slow down a little, then try again." };
  if (status === 503) return { kind: "paused", text: "The playtest is paused right now. Try again later." };
  return null;
}

/**
 * Whether the page should ask the gateway about pending feedback: in gateway mode, and between runs.
 * @param {any} state a validated `/api/state`
 */
export function wantsFeedbackCheck(state) {
  return Boolean(state && isObj(state.gateway) && ["finished", "error", "builder", "paused", "ready"].includes(state.status));
}
