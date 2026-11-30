import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { applyEvent, chronicleRows, emptyChronicle, epilogueModel, mountChronicle } from "../dm/dm-chronicle.js";
import { POLL_MS, createPoll, isLive } from "../dm/dm-poll.js";

function entry(id, rev, text, { event = 1, viewer = "bram", beat = "scene_enter", source = rev ? "llm" : "offline" } = {}) {
  return { speaker: { kind: "narrator" }, beat, line: { request_id: id, event_id: event, text, source, rev, audience: "viewer", viewer_ids: [viewer] } };
}

function detail(narration, over = {}) {
  return { viewer: "bram", event_id: 10, mode: "exploration", events: [], hooks: [], narration, ...over };
}

test("a known line changes only for a higher rev, and keeps its place", () => {
  let s = applyEvent(emptyChronicle(), detail([entry("a", 0, "Template A"), entry("b", 0, "Template B", { event: 2 })]));
  const before = JSON.stringify(s);
  const texts = () => chronicleRows(s).map((r) => [r.id, r.rev, r.text, r.source]);
  const b = ["b", 0, "Template B", "template"];
  const next = applyEvent(s, detail([entry("a", 1, "Model A")]));
  assert.equal(JSON.stringify(s), before, "the input state is not changed");
  s = next;
  assert.deepEqual(texts(), [["a", 1, "Model A", "llm"], b]);
  for (const late of [entry("a", 0, "Older"), entry("a", 1, "Equal"), entry("a", -1, "Lower"), entry("a", "2", "Not a number"), entry("a", NaN, "NaN"), entry("a", 1.5, "Fraction")]) {
    s = applyEvent(s, detail([late]));
    assert.deepEqual(texts(), [["a", 1, "Model A", "llm"], b]);
  }
  s = applyEvent(s, detail([entry("a", 2, "Other seat", { viewer: "talia" }), entry("a", 2, "Too early", { event: 11 })]));
  assert.deepEqual(texts()[0], ["a", 1, "Model A", "llm"]);
  s = applyEvent(s, detail([entry("a", 2, "Moved", { event: 9, beat: "retreat" })]));
  assert.deepEqual(chronicleRows(s).map((r) => [r.id, r.beat, r.text]), [["a", "Scene opening", "Moved"], ["b", "Scene opening", "Template B"]]);
  s = applyEvent(emptyChronicle(), detail([entry("a", 1, "Model first"), entry("a", 0, "Template second")]));
  assert.equal(chronicleRows(s)[0].text, "Model first", "order in one reply doesn't matter");
});

test("each seat has its own lines and replacements, and the epilogue follows its line", () => {
  let s = applyEvent(emptyChronicle(), detail([entry("a", 0, "Bram's")]));
  s = applyEvent(s, detail([entry("a", 1, "Talia's", { viewer: "talia" })], { viewer: "talia" }));
  assert.equal(chronicleRows(s)[0].text, "Talia's");
  s = applyEvent(s, detail([]));
  assert.equal(chronicleRows(s)[0].text, "Bram's");
  const end = { hook: "resolution", event_id: 9, payload: { outcome: "victory", summary_facts: {} } };
  s = applyEvent(s, detail([entry("end", 0, "It ends.", { event: 9, beat: "resolution" })], { hooks: [end] }));
  assert.deepEqual([epilogueModel(s).text, epilogueModel(s).source], ["It ends.", "template"]);
});

/** A DOM stand-in that has textContent only. Anything else that takes markup throws. */
class FakeNode {
  constructor(tag) {
    Object.assign(this, { tag, children: [], className: "", hidden: false, scrollHeight: 50, scrollTop: 0, parentNode: null, writes: 0, value: "" });
  }
  get textContent() {
    return this.value;
  }
  set textContent(v) {
    this.value = String(v);
    this.writes += 1;
  }
  set innerHTML(_) {
    throw new Error("markup is not allowed");
  }
  setAttribute() {}
  append(...nodes) {
    for (const n of nodes) n.parentNode = this;
    this.children.push(...nodes);
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }
}

test("a replacement updates its own row with textContent only, without rebuilding or scrolling", () => {
  let listen = null;
  globalThis.document = { createElement: (tag) => new FakeNode(tag), addEventListener: (_, fn) => (listen = fn) };
  try {
    const root = new FakeNode("section");
    mountChronicle(root);
    const send = (narration) => listen({ detail: detail(narration) });
    send([entry("a", 0, "Template A"), entry("b", 0, "Template B", { event: 2 })]);
    const list = root.children[1].children.find((n) => n.tag === "ol");
    const rows = [...list.children];
    const [, textA] = rows[0].children;
    const [, textB] = rows[1].children;
    list.scrollTop = 7;
    const markup = "<img src=x onerror=alert(1)>";
    send([entry("a", 1, markup), entry("b", 0, "Ignored")]);
    assert.deepEqual(list.children, rows, "the same row nodes");
    assert.equal(list.scrollTop, 7);
    assert.deepEqual([textA.textContent, textB.textContent, textB.writes], [markup, "Template B", 1]);
    assert.equal(rows[0].children.at(-1).textContent, "llm");
    send([entry("a", 1, "Equal"), entry("c", 0, "New", { event: 3 })]);
    assert.equal(textA.textContent, markup);
    assert.deepEqual([list.children.length, list.children[0], list.scrollTop], [3, rows[0], 50]);
  } finally {
    delete globalThis.document;
  }
});

function rig() {
  const r = { timers: [], asked: [], applied: [], eventId: 5, replies: [] };
  r.poll = createPoll({
    fetchView: (viewer) => {
      r.asked.push(viewer);
      return new Promise((resolve, reject) => r.replies.push({ resolve, reject }));
    },
    apply: (viewer, narration) => r.applied.push([viewer, narration]),
    getEventId: () => r.eventId,
    schedule: (fn, ms) => {
      const t = { fn, ms, live: true };
      r.timers.push(t);
      return t;
    },
    cancel: (t) => (t.live = false),
  });
  r.due = () => r.timers.filter((t) => t.live);
  r.fire = () => {
    const [t] = r.due();
    t.live = false;
    t.fn();
  };
  r.reply = async (body, i = r.replies.length - 1) => {
    if (body instanceof Error) r.replies[i].reject(body);
    else r.replies[i].resolve(body);
    await new Promise((done) => setImmediate(done));
  };
  return r;
}

test("polling runs only for a live seat", () => {
  for (const rev of [0, 3]) assert.equal(isLive(rev), true);
  for (const rev of [null, undefined, -1, 1.5, "1", NaN]) {
    assert.equal(isLive(rev), false);
    const r = rig();
    r.poll.watch("bram", rev);
    assert.deepEqual(r.due(), []);
  }
  const r = rig();
  r.poll.watch(null, 0); // the party view
  assert.deepEqual(r.due(), []);
  r.poll.watch("bram", 0);
  assert.deepEqual(r.due().map((t) => t.ms), [POLL_MS]);
  assert.equal(POLL_MS, 2000);
  r.poll.watch(null, undefined);
  assert.deepEqual(r.due(), []);
});

test("requests never overlap, and errors don't stop the polling", async () => {
  const r = rig();
  r.poll.watch("bram", 0);
  for (const body of [{ narration_rev: 0, narration: [] }, null, new Error("down")]) {
    r.fire();
    assert.deepEqual(r.due(), [], "nothing is scheduled while a request is out");
    await r.reply(body);
    assert.equal(r.due().length, 1);
  }
  assert.deepEqual(r.asked, ["bram", "bram", "bram"]);
  assert.deepEqual(r.applied, []);
  r.fire();
  await r.reply({ narration_rev: null, narration: [] });
  assert.deepEqual(r.due(), [], "the server's narrator isn't llm any more");
});

test("narration is passed on when the rev or this client's event changes", async () => {
  const r = rig();
  r.poll.watch("bram", 0);
  const tick = async (body) => {
    r.fire();
    await r.reply(body);
  };
  await tick({ narration_rev: 0, narration: ["same"] });
  assert.equal(r.applied.length, 0);
  await tick({ narration_rev: 1, narration: ["one"] });
  await tick({ narration_rev: 1, narration: ["one"] });
  assert.deepEqual(r.applied, [["bram", ["one"]]]);
  r.eventId = 6; // a line held back as too early can be shown now
  await tick({ narration_rev: 1, narration: ["one"] });
  await tick({ narration_rev: 2, narration: "junk" });
  assert.deepEqual(r.applied.slice(1), [["bram", ["one"]], ["bram", []]]);
});

test("a reply for another seat or an older load is dropped", async () => {
  const r = rig();
  r.poll.watch("bram", 0);
  r.fire();
  r.poll.watch("talia", 0);
  assert.equal(r.due().length, 1);
  await r.reply({ narration_rev: 9, narration: ["bram's"] }, 0);
  assert.deepEqual(r.applied, []);
  assert.equal(r.due().length, 1, "still just one timer");
  r.fire();
  assert.deepEqual(r.asked, ["bram", "talia"]);
  r.poll.stop();
  await r.reply({ narration_rev: 9, narration: ["late"] }, 1);
  assert.deepEqual([r.applied, r.due()], [[], []]);
});

test("the page's poll passes narration on and never renders, sends or clears anything", () => {
  const src = readFileSync(new URL("../dm/dm.js", import.meta.url), "utf8");
  const start = src.indexOf("const poll = createPoll({");
  const block = src.slice(start, src.indexOf("\n});\n", start));
  assert.match(block, /quiet: true/);
  assert.match(block, /if \(viewer === game\.viewer\) emit\(\{ viewer, event_id: game\.eventId,/);
  assert.doesNotMatch(block, /render|post\(|sendIntent|loadViewer|game\.\w+ =|ui\./);
  assert.match(src, /poll\.watch\(isTable \? null : viewer, r\.body\.narration_rev\);/);
  for (const f of ["dm-poll.js", "dm-chronicle.js"]) {
    const code = readFileSync(new URL(`../dm/${f}`, import.meta.url), "utf8");
    assert.doesNotMatch(code, /innerHTML|outerHTML|insertAdjacentHTML|\beval\b|new Function|\.style\b/, f);
  }
});
