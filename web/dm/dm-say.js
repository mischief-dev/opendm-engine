/**
 * Free-text box for the AI DM table (#239).
 *
 * Say something -> POST /api/dm/say -> a proposal -> Confirm sends that intent
 * through the normal /api/dm/intent, where the engine decides. Nothing is sent
 * without Confirm.
 *
 * A proposal belongs to one (viewer, mode, open choice, event id). When any of
 * them changes it is dropped, and Confirm checks again, so it can never be
 * sent for another seat or a later moment. Server text is only set with
 * textContent. Typed moves ("move 15 30") keep their own box.
 */

import { titleWords } from "./dm-model.js";

export const SAY_TEXT_MAX = 200;
export const STALE_TEXT = "Something changed at the table. Say it again.";

/** What a proposal is tied to. A different key means the proposal is stale. */
export function sayKey(ctx) {
  return JSON.stringify([ctx.viewer, ctx.mode, ctx.openChoice ?? null, ctx.eventId]);
}

/** "Open the oak door", from what this viewer's client already shows, or null if it doesn't show it. */
export function proposalLabel(proposal, ctx) {
  const it = proposal && proposal.status === "matched" ? proposal.intent : null;
  if (!it || it.actor_id !== ctx.viewer) return null;
  if (it.type === "choose") {
    const c = ctx.openChoice;
    const o = c && c.choice_id === it.choice_id ? (c.options || []).find((x) => x.id === it.option_id) : null;
    return o ? String(o.label) : null;
  }
  if (it.type === "interact" && it.object) {
    const o = Object.hasOwn(ctx.objects, it.object.object_id) ? ctx.objects[it.object.object_id] : null;
    return o && (o.actions || []).includes(it.object.action) ? `${titleWords(it.object.action)}: ${o.name}` : null;
  }
  return null;
}

/** The box's logic, with no DOM. `state` is `{ label, message, waiting }`. */
export function createSay({ getContext, api, send, onChange = () => {} }) {
  const state = { label: "", message: "", waiting: false };
  let pending = null; // { key, intent }
  let shownKey = null;
  let seq = 0;

  function set(label = "", message = "", waiting = false) {
    if (!label) pending = null;
    Object.assign(state, { label, message, waiting });
    onChange(state);
  }

  function clear() {
    seq += 1; // also drops any reply still on its way
    set();
  }

  return {
    state,
    clear,
    /** Call after every render: drops whatever belongs to an older context. */
    refresh() {
      const key = sayKey(getContext());
      if (shownKey !== null && shownKey !== key) clear();
      shownKey = key;
    },
    async submit(text) {
      const ctx = getContext();
      const said = String(text || "").trim();
      if (!said || !ctx.canSay || ctx.busy) return;
      clear();
      const mine = seq;
      const key = sayKey(ctx);
      shownKey = key;
      set("", "", true);
      const r = await api("POST", "/api/dm/say", { viewer: ctx.viewer, text: said });
      if (mine !== seq) return;
      const now = getContext();
      if (sayKey(now) !== key) return set("", STALE_TEXT);
      if (!r) return set();
      if (r.status !== 200) return set("", (r.body && r.body.error) || `HTTP ${r.status}`);
      if (r.body.event_id !== now.eventId) return set("", STALE_TEXT);
      const proposal = r.body.proposal || {};
      if (proposal.status !== "matched") return set("", proposal.message || STALE_TEXT);
      const label = proposalLabel(proposal, now);
      if (!label) return set("", STALE_TEXT);
      pending = { key, intent: proposal.intent };
      set(label);
    },
    /** Sends the shown proposal at most once, and only in the context it was made for. */
    confirm() {
      const ctx = getContext();
      if (!pending || ctx.busy) return;
      const { key, intent } = pending;
      clear();
      if (!ctx.canSay || key !== sayKey(ctx) || intent.actor_id !== ctx.viewer) return set("", STALE_TEXT);
      send(intent);
    },
  };
}

/** Build the box inside `host`. Returns the controller; call `refresh()` after each render. */
export function mountSay(host, deps) {
  const make = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text) n.textContent = text;
    return n;
  };
  const button = (cls, text, onClick) => {
    const b = make("button", cls, text);
    b.type = "button";
    b.addEventListener("click", onClick);
    return b;
  };
  const input = make("input");
  input.type = "text";
  input.id = "dm-say-text";
  input.maxLength = SAY_TEXT_MAX;
  input.placeholder = "Say what you do: open the oak door";
  input.setAttribute("aria-label", "Say what you do");
  const out = make("p", "dm-say-out");
  out.setAttribute("aria-live", "polite");
  const yes = button("btn primary", "Confirm", () => say.confirm());
  const no = button("btn", "Cancel", () => say.clear());
  const go = button("btn", "Say", () => say.submit(input.value));

  function draw() {
    const { label, message, waiting } = say.state;
    const { canSay } = deps.getContext();
    input.disabled = !canSay;
    go.disabled = !canSay || waiting;
    out.textContent = label ? `Do this? ${label}` : message;
    out.hidden = !out.textContent;
    yes.hidden = !label;
    no.hidden = !label;
  }

  const say = createSay({ ...deps, onChange: draw });
  input.addEventListener("input", () => say.clear()); // edited text no longer matches the proposal
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") say.submit(input.value);
  });
  const row = make("div", "dm-row");
  row.append(input, go);
  const answer = make("div", "dm-row");
  answer.append(yes, no);
  host.replaceChildren(row, out, answer);
  return {
    ...say,
    refresh() {
      say.refresh();
      draw();
    },
  };
}
