import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { parseMoveCommand } from "../dm/dm-model.js";
import { STALE_TEXT, createSay, mountSay, proposalLabel, sayKey } from "../dm/dm-say.js";

const CHOICE = { choice_id: "fate", prompt: "Now?", options: [{ id: "free", label: "Free Wren" }], for_actor_ids: [] };
const OPEN = { type: "interact", actor_id: "bram", object: { actor_id: "bram", object_id: "d1", action: "open" } };
const CHOOSE = { type: "choose", actor_id: "bram", choice_id: "fate", option_id: "free" };

function table(intent = OPEN) {
  const t = {
    ctx: { viewer: "bram", mode: "exploration", openChoice: CHOICE, eventId: 5, objects: { d1: { id: "d1", name: "oak door", actions: ["open"] } }, busy: false, canSay: true },
    reply: { status: 200, body: { ok: true, event_id: 5, proposal: { status: "matched", kind: "object", intent } } },
    calls: [],
    sent: [],
  };
  t.deps = {
    getContext: () => ({ ...t.ctx }),
    api: async (...args) => {
      t.calls.push(args);
      return t.reply;
    },
    send: (i) => t.sent.push(i),
  };
  t.say = createSay(t.deps);
  t.say.refresh();
  return t;
}

const CHANGES = {
  viewer: { viewer: "talia" },
  mode: { mode: "combat" },
  "open choice": { openChoice: null },
  event_id: { eventId: 6 },
};

test("nothing is sent until Confirm, and Confirm sends once", async () => {
  for (const [intent, label] of [[OPEN, "Open: oak door"], [CHOOSE, "Free Wren"]]) {
    const t = table(intent);
    await t.say.submit("  some words ");
    assert.deepEqual(t.calls, [["POST", "/api/dm/say", { viewer: "bram", text: "some words" }]]);
    assert.equal(t.say.state.label, label);
    assert.deepEqual(t.sent, []);
    t.say.refresh(); // an unchanged re-render keeps it
    t.say.confirm();
    t.say.confirm();
    assert.deepEqual(t.sent, [intent]);
  }
});

test("a proposal is cleared when the viewer, mode, open choice or event id changes", async () => {
  for (const [what, change] of Object.entries(CHANGES)) {
    const t = table();
    await t.say.submit("open it");
    const old = t.ctx;
    t.ctx = { ...t.ctx, ...change };
    t.say.refresh();
    assert.equal(t.say.state.label, "", what);
    t.ctx = old; // going back doesn't revive it
    t.say.refresh();
    t.say.confirm();
    assert.deepEqual(t.sent, [], what);
  }
});

test("Confirm checks the context itself, even with no re-render", async () => {
  for (const [what, change] of [...Object.entries(CHANGES), ["turn", { canSay: false }]]) {
    const t = table();
    await t.say.submit("open it");
    Object.assign(t.ctx, change);
    t.say.confirm();
    assert.deepEqual(t.sent, [], what);
    assert.equal(t.say.state.message, STALE_TEXT);
    assert.equal(t.say.state.label, "");
  }
});

test("a reply that arrives after a change, a cancel or a newer request is dropped", async () => {
  for (const [what, change] of Object.entries(CHANGES)) {
    for (const rerender of [true, false]) {
      const t = table();
      const p = t.say.submit("open it");
      Object.assign(t.ctx, change);
      if (rerender) t.say.refresh();
      await p;
      assert.equal(t.say.state.label, "", what);
      t.say.confirm();
      assert.deepEqual(t.sent, [], what);
    }
  }
  const t = table();
  const p = t.say.submit("open it");
  t.say.clear();
  await p;
  assert.equal(t.say.state.label, "");
  // The first reply comes back last: only the newer request counts.
  const replies = [];
  t.deps.api = null;
  const say = createSay({ ...t.deps, api: () => new Promise((done) => replies.push(done)) });
  const first = say.submit("one");
  const second = say.submit("two");
  replies[1]({ status: 200, body: { event_id: 5, proposal: { status: "unclear", message: "Again?" } } });
  replies[0](t.reply);
  await Promise.all([first, second]);
  assert.equal(say.state.label, "");
  assert.equal(say.state.message, "Again?");
});

test("a stale, foreign or unknown proposal is never shown", async () => {
  const bad = [
    { ...OPEN, actor_id: "talia" },
    { ...OPEN, object: { ...OPEN.object, object_id: "other" } },
    { ...OPEN, object: { ...OPEN.object, object_id: "constructor" } },
    { ...OPEN, object: { ...OPEN.object, action: "bash" } },
    { ...CHOOSE, option_id: "other" },
    { ...CHOOSE, choice_id: "other" },
    { type: "retreat", actor_id: "bram", exit_id: "x" },
  ];
  for (const intent of bad) {
    const t = table(intent);
    assert.equal(proposalLabel(t.reply.body.proposal, t.ctx), null);
    await t.say.submit("x");
    t.say.confirm();
    assert.deepEqual(t.sent, []);
  }
  const t = table();
  t.reply.body.event_id = 6; // the server has moved on
  await t.say.submit("x");
  assert.equal(t.say.state.message, STALE_TEXT);
  assert.equal(t.say.state.label, "");
});

test("ask-again, errors, cancel, and when the box is off", async () => {
  const t = table();
  t.reply = { status: 200, body: { event_id: 5, proposal: { status: "unclear", message: "Say it plainly." } } };
  await t.say.submit("hm");
  assert.deepEqual(t.say.state, { label: "", message: "Say it plainly.", waiting: false });
  t.reply = { status: 400, body: { error: "Too long." } };
  await t.say.submit("hm");
  assert.equal(t.say.state.message, "Too long.");
  t.reply = null;
  await t.say.submit("hm");
  assert.equal(t.say.state.waiting, false);
  const n = t.calls.length;
  await t.say.submit("   ");
  t.ctx.canSay = false;
  await t.say.submit("open");
  assert.equal(t.calls.length, n);
  const c = table();
  await c.say.submit("open");
  c.ctx.busy = true; // another request is in flight: keep the proposal, send nothing yet
  c.say.confirm();
  assert.equal(c.say.state.label, "Open: oak door");
  c.say.clear();
  c.ctx.busy = false;
  c.say.confirm();
  assert.deepEqual(c.sent, []);
  assert.notEqual(sayKey(c.ctx), sayKey({ ...c.ctx, eventId: 6 }));
});

test("mounted box: text only, Confirm and Cancel only with a proposal, editing clears it", async () => {
  class Node {
    constructor() {
      this.on = {};
      this.kids = [];
      this.attrs = {};
      this.textContent = "";
    }
    addEventListener(k, f) {
      this.on[k] = f;
    }
    setAttribute(k, v) {
      this.attrs[k] = v;
    }
    append(...k) {
      this.kids.push(...k);
    }
    replaceChildren(...k) {
      this.kids = k;
    }
  }
  globalThis.document = { createElement: () => new Node() };
  try {
    const t = table();
    t.ctx.objects.d1.name = "<img src=x>";
    const host = new Node();
    const box = mountSay(host, t.deps);
    box.refresh();
    const [row, out, answer] = host.kids;
    const [input, go] = row.kids;
    const [yes, no] = answer.kids;
    assert.deepEqual([yes.hidden, no.hidden, out.hidden, input.disabled], [true, true, true, false]);
    input.value = "open the door";
    await go.on.click();
    assert.equal(out.textContent, "Do this? Open: <img src=x>");
    assert.equal(yes.hidden, false);
    input.on.input();
    assert.equal(yes.hidden, true);
    await input.on.keydown({ key: "Enter" });
    no.on.click();
    assert.equal(yes.hidden, true);
    await go.on.click();
    yes.on.click();
    assert.deepEqual(t.sent, [OPEN]);
    t.ctx.canSay = false;
    box.refresh();
    assert.equal(input.disabled, true);
  } finally {
    delete globalThis.document;
  }
});

test("dm-say.js is CSP-safe, is wired into dm.js, and typed moves still work", () => {
  const src = readFileSync(new URL("../dm/dm-say.js", import.meta.url), "utf8");
  assert.doesNotMatch(src, /innerHTML|outerHTML|insertAdjacentHTML|\beval\b|new Function|\.style\b/);
  assert.doesNotMatch(src, /api\/dm\/intent["'`]/); // only send() reaches the engine
  const dm = readFileSync(new URL("../dm/dm.js", import.meta.url), "utf8");
  assert.match(dm, /ui\.say\.refresh\(\)/);
  assert.match(dm, /game\.eventId = v\.event_id/);
  assert.match(dm, /game\.eventId = b\.event_id/);
  assert.deepEqual(parseMoveCommand("move 15 30"), { ok: true, to: { x: 15, y: 30 } });
});

test("crisis replies share the event id update, and a pause changes the say context", () => {
  const src = readFileSync(new URL("../dm/dm.js", import.meta.url), "utf8");
  const fn = (name) => src.slice(src.indexOf(`function ${name}(`)).split("\n}\n")[0];
  assert.match(fn("sendDecision"), /post\("\/api\/dm\/decision"/);
  assert.match(fn("sendIntent"), /post\("\/api\/dm\/intent"/);
  assert.match(fn("post"), /game\.eventId = b\.event_id/);
  assert.match(fn("sayContext"), /playPaused\(game\.director\) \? "paused" : game\.mode/);
  assert.match(fn("renderAll"), /ui\.say\.refresh\(\)/);
});
