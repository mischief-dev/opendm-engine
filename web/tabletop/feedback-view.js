/**
 * The hosted-playtest feedback panel (#181): 3 ratings, free text, and one question about a real decision in the
 * run. It's shown only behind the playtest gateway and only when the gateway says feedback is owed. Text from the
 * gateway (the question) is rendered with textContent only.
 */

import { el, notice } from "../lib/board-view.js";
import {
  MAX_ANSWER_CHARS,
  MAX_TEXT_CHARS,
  MIN_TEXT_CHARS,
  RATING_KEYS,
  RATING_LABELS,
  feedbackPayload,
  feedbackProblems,
  gatewayNote,
  validatePending,
} from "./feedback-model.js";

/**
 * Ask the gateway whether feedback is owed, and if so render the form into `box`.
 * @param {HTMLElement} box
 * @param {{ onUnlocked?: () => void }} [opts]
 */
export async function refreshFeedbackPanel(box, opts = {}) {
  let res;
  let data;
  try {
    res = await fetch("/gw/feedback/pending", { method: "GET", cache: "no-store", credentials: "same-origin", redirect: "error" });
    data = await res.json();
  } catch {
    box.hidden = true;
    return;
  }
  const note = gatewayNote(res.status, data && data.reason);
  if (note) {
    box.hidden = false;
    box.replaceChildren(notice("warn", note.text, []));
    return;
  }
  const checked = res.ok ? validatePending(data) : { ok: false };
  if (!checked.ok || !checked.pending.locked) {
    box.hidden = true;
    box.replaceChildren();
    return;
  }
  renderForm(box, checked.pending, opts);
}

function ratingRow(key, draft, onChange) {
  const name = `fb-${key}`;
  const group = el("div", { class: "rp-row tt-fb-scale", role: "radiogroup", "aria-label": RATING_LABELS[key] });
  for (let v = 1; v <= 5; v += 1) {
    const input = el("input", { type: "radio", name, value: String(v), id: `${name}-${v}` });
    input.addEventListener("change", () => {
      draft.ratings[key] = v;
      onChange();
    });
    group.append(el("label", { for: `${name}-${v}`, class: "tt-fb-pt" }, [input, String(v)]));
  }
  return el("fieldset", { class: "tt-fb-rating" }, [el("legend", { text: RATING_LABELS[key] }), group]);
}

function renderForm(box, pending, opts) {
  const draft = { ratings: Object.fromEntries(RATING_KEYS.map((k) => [k, null])), text: "", answer: "" };
  const problems = el("ul", { class: "detail tt-fb-problems", "aria-live": "polite" });
  const status = el("div", { class: "tt-fb-status", "aria-live": "polite" });
  const send = el("button", { type: "button", class: "btn primary", text: "Send feedback" });

  const text = el("textarea", {
    class: "tt-fb-text",
    rows: "5",
    maxlength: String(MAX_TEXT_CHARS),
    "aria-label": "What worked, what didn't, what surprised you",
    placeholder: `What worked, what didn't, what surprised you? (at least ${MIN_TEXT_CHARS} characters)`,
  });
  const count = el("span", { class: "hint tt-fb-count", text: `0 / ${MIN_TEXT_CHARS}` });

  const children = [
    el("h2", { class: "sec-h", text: "Feedback on your last AI run" }),
    el("p", { class: "hint", text: "Your next AI run unlocks once you send this. Offline play is always open." }),
    ...RATING_KEYS.map((k) => ratingRow(k, draft, update)),
    text,
    count,
  ];
  let answer = null;
  if (pending.question) {
    answer = el("textarea", {
      class: "tt-fb-answer",
      rows: "3",
      maxlength: String(MAX_ANSWER_CHARS),
      "aria-label": "Your answer to the question",
    });
    answer.addEventListener("input", () => {
      draft.answer = answer.value;
      update();
    });
    children.push(el("p", { class: "tt-fb-q" }, [el("b", { text: "One decision from this run: " }), pending.question.text]), answer);
  }
  children.push(problems, el("div", { class: "rp-row" }, [send]), status);

  text.addEventListener("input", () => {
    draft.text = text.value;
    count.textContent = `${text.value.trim().length} / ${MIN_TEXT_CHARS}`;
    update();
  });

  function update() {
    const list = feedbackProblems(draft, pending.question);
    problems.replaceChildren(...list.map((p) => el("li", { text: p })));
    send.disabled = list.length > 0;
  }

  send.addEventListener("click", async () => {
    if (feedbackProblems(draft, pending.question).length) return;
    send.disabled = true;
    let res;
    let data;
    try {
      res = await fetch("/gw/feedback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(feedbackPayload(draft, pending)),
        cache: "no-store",
        credentials: "same-origin",
        redirect: "error",
      });
      data = await res.json();
    } catch {
      status.replaceChildren(notice("err", "The playtest gateway did not answer. Try again.", []));
      send.disabled = false;
      return;
    }
    if (res.ok) {
      box.replaceChildren(notice("info", "Thanks! Your next AI run is unlocked.", []));
      if (opts.onUnlocked) opts.onUnlocked();
      return;
    }
    const note = gatewayNote(res.status, data && data.reason);
    const detail = data && typeof data.error === "string" ? [data.error.slice(0, 300)] : [];
    status.replaceChildren(notice(note ? "warn" : "err", note ? note.text : "That feedback was not accepted.", detail));
    send.disabled = false;
  });

  box.hidden = false;
  box.replaceChildren(el("section", { class: "panel pad tt-feedback", "aria-label": "Playtest feedback" }, children));
  update();
}
