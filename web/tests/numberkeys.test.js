// #345: number keys pick Legal Actions rows.
import assert from "node:assert/strict";
import test from "node:test";

import { numberKeyHint, numberKeyStep } from "../tabletop/tabletop-model.js";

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
