// #345: number keys pick Legal Actions rows.
import assert from "node:assert/strict";
import test from "node:test";

import { cancelsNumberBuffer, numberKeyAllowed, numberKeyHint, numberKeyStep } from "../tabletop/tabletop-model.js";

const press = (keys, count) => {
  let buffer = "";
  const out = [];
  for (const k of keys) {
    const s = numberKeyStep(buffer, k, count);
    buffer = s.buffer;
    out.push(s);
  }
  return out;
};

test("1-9 choose at once when no longer number fits", () => {
  for (let i = 1; i <= 9; i += 1) assert.deepEqual(numberKeyStep("", String(i), 9), { buffer: "", choose: i, wait: false, handled: true });
  assert.equal(numberKeyStep("", "3", 25).choose, 3, "3 can't start 30+ in a 25-row list");
});

test("out-of-range digits do nothing", () => {
  assert.deepEqual(numberKeyStep("", "7", 5), { buffer: "", choose: null, wait: false, handled: true });
  assert.equal(numberKeyStep("", "0", 12).choose, null);
  assert.equal(numberKeyStep("", "0", 12).buffer, "");
  assert.equal(numberKeyStep("", "4", 0).handled, false, "no menu: keys pass through");
});

test("two-digit rows: buffer, then choose on the second digit", () => {
  const [a, b] = press(["1", "2"], 15);
  assert.deepEqual(a, { buffer: "1", choose: null, wait: true, handled: true }, "1 could start 10-15");
  assert.deepEqual(b, { buffer: "", choose: 12, wait: false, handled: true });
});

test("a digit that would overflow starts a new number", () => {
  const [a, b] = press(["1", "7"], 15);
  assert.equal(a.wait, true);
  assert.equal(b.choose, 7, "17 > 15, so 7 is chosen on its own");
});

test("Enter confirms a buffered short number; the page's timeout does the same", () => {
  const first = numberKeyStep("", "1", 15);
  assert.equal(first.wait, true);
  assert.deepEqual(numberKeyStep(first.buffer, "Enter", 15), { buffer: "", choose: 1, wait: false, handled: true });
  assert.equal(numberKeyStep("", "Enter", 15).handled, false, "Enter with nothing typed keeps its normal meaning");
});

test("Escape and other keys clear the buffer without being swallowed", () => {
  assert.deepEqual(numberKeyStep("1", "Escape", 15), { buffer: "", choose: null, wait: false, handled: false });
  assert.deepEqual(numberKeyStep("1", "a", 15), { buffer: "", choose: null, wait: false, handled: false });
});

test("hint text", () => {
  assert.equal(numberKeyHint(0), "");
  assert.equal(numberKeyHint(6), "Press 1–6 to choose.");
  assert.match(numberKeyHint(12), /^Type 1–12 to choose/);
  assert.match(numberKeyHint(12, "1"), /^Choosing 1…/);
});

// #113 MF1: a buffered digit must never fire after the player moved on.
const LIVE = { activeTag: "BODY", editable: false, dialogOpen: false, status: "awaiting_input", busy: false, menuLength: 15 };

test("numberKeyAllowed: baseline is allowed", () => {
  assert.equal(numberKeyAllowed(LIVE), true);
});

test("numberKeyAllowed: focus in an input, textarea, select or editable blocks keys and the send", () => {
  for (const tag of ["INPUT", "TEXTAREA", "SELECT", "input"]) assert.equal(numberKeyAllowed({ ...LIVE, activeTag: tag }), false, tag);
  assert.equal(numberKeyAllowed({ ...LIVE, activeTag: "DIV", editable: true }), false);
  assert.equal(numberKeyAllowed({ ...LIVE, activeTag: "BUTTON" }), true, "a focused action button is fine");
});

test("numberKeyAllowed: an open dialog (the sheet) blocks keys and the send", () => {
  assert.equal(numberKeyAllowed({ ...LIVE, dialogOpen: true }), false);
});

test("numberKeyAllowed: off-turn, busy or no menu blocks", () => {
  assert.equal(numberKeyAllowed({ ...LIVE, status: "running" }), false);
  assert.equal(numberKeyAllowed({ ...LIVE, busy: true }), false);
  assert.equal(numberKeyAllowed({ ...LIVE, menuLength: 0 }), false);
});

test("cancelsNumberBuffer: dialog opening cancels", () => {
  assert.equal(cancelsNumberBuffer("dialog-open"), true);
});

test("cancelsNumberBuffer: focus entering a field cancels, focus on a button does not", () => {
  assert.equal(cancelsNumberBuffer("focusin", { targetTag: "INPUT" }), true);
  assert.equal(cancelsNumberBuffer("focusin", { targetTag: "TEXTAREA" }), true);
  assert.equal(cancelsNumberBuffer("focusin", { targetTag: "DIV", editable: true }), true);
  assert.equal(cancelsNumberBuffer("focusin", { targetTag: "BUTTON" }), false);
});

test("cancelsNumberBuffer: any pointer press cancels (clicking a party card or the Say box)", () => {
  assert.equal(cancelsNumberBuffer("pointerdown", { targetTag: "LI" }), true);
  assert.equal(cancelsNumberBuffer("keydown"), false);
});

test("CTO repro: press 1, then click into the Say box -> nothing is sent", () => {
  // The page: keydown buffers "1" (15 rows, so it waits); the Say click is a pointerdown + focusin on INPUT.
  let buffer = numberKeyStep("", "1", 15).buffer;
  assert.equal(buffer, "1");
  if (cancelsNumberBuffer("pointerdown", { targetTag: "INPUT" })) buffer = "";
  // Even if the timer had already been queued, the pre-send check refuses with focus in the input.
  const sendAllowed = buffer !== "" && numberKeyAllowed({ ...LIVE, activeTag: "INPUT" });
  assert.equal(buffer, "");
  assert.equal(sendAllowed, false);
});
