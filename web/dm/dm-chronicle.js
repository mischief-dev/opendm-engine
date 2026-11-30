/**
 * The Chronicle and epilogue panels of the AI DM table (#238; mockup tabs 1 and 2).
 *
 * Mounts into `<section id="dm-chronicle">` and reads only the `dm:event`
 * CustomEvent: `{ viewer, event_id, mode, events, hooks, narration }`. Each
 * narration entry is `{ speaker, beat, line }`, where `line` is the contract's
 * NarrationLine. All text is untrusted and only ever set with textContent.
 *
 * The model functions touch no DOM, so web/tests can run them under node.
 */

const MAX_LINES = 201; // the server's cap: the opening plus the last 200
const BEATS = {
  scene_enter: "Scene opening",
  encounter_start: "Encounter",
  combat_outcome: "Combat",
  secret_revealed: "Secret",
  object_used: "Object",
  arc_stage_changed: "Arc",
  choice_prompt: "Choice",
  resolution: "Epilogue",
  retreat: "Retreat",
  party_status: "Party",
};
const OUTCOMES = {
  victory: { title: "Epilogue: victory", label: "Victory" },
  defeat: { title: "Epilogue: defeat", label: "Defeat" },
  retreat: { title: "Epilogue: the story is unfinished", label: "Retreated" },
  choice: { title: "Epilogue: the choice is made", label: "Choice made" },
};
const SOURCES = { offline: "template", broker: "llm", llm: "llm" };
const revOf = (entry) => (Number.isInteger(entry.line.rev) ? entry.line.rev : 0);
const own = (map, key) => (typeof key === "string" && Object.hasOwn(map, key) ? map[key] : undefined);

const labelKey = (choiceId, optionId) => (typeof choiceId === "string" && typeof optionId === "string" ? JSON.stringify([choiceId, optionId]) : null);

/** An empty Chronicle: nothing is shown until a viewer is picked. */
export function emptyChronicle() {
  return { viewer: null, byViewer: {} };
}

function emptyBook() {
  return { lines: [], labels: {}, resolution: null };
}

function validEntry(entry, viewer, eventId) {
  const line = entry && entry.line;
  return Boolean(
    line &&
      typeof line.text === "string" &&
      line.text &&
      typeof line.request_id === "string" &&
      Number.isInteger(line.event_id) &&
      line.event_id <= eventId && // never ahead of the events this client has
      Array.isArray(line.viewer_ids) &&
      line.viewer_ids.includes(viewer),
  );
}

/**
 * Fold one `dm:event` detail into the Chronicle and return the new state. Lines
 * are kept per viewer, in event order, once per `request_id`, so a reconnect or
 * a viewer switch (which sends the whole Chronicle again) never repeats one. A
 * known `request_id` takes the new text only when its `rev` is higher (#253).
 */
export function applyEvent(state, detail) {
  if (!detail || typeof detail.viewer !== "string" || !Number.isInteger(detail.event_id)) return state;
  const viewer = detail.viewer;
  const old = own(state.byViewer, viewer) || emptyBook();
  const book = { lines: [...old.lines], labels: { ...old.labels }, resolution: old.resolution };
  for (const h of Array.isArray(detail.hooks) ? detail.hooks : []) {
    const p = (h && h.payload) || {};
    if (h && h.hook === "choice_prompt") {
      for (const o of Array.isArray(p.options) ? p.options : []) {
        const key = o ? labelKey(p.choice_id, o.id) : null;
        if (key && typeof o.label === "string") book.labels[key] = o.label;
      }
    } else if (h && h.hook === "resolution" && h.event_id <= detail.event_id) {
      const facts = p.summary_facts || {};
      book.resolution = { outcome: p.outcome, key: labelKey(facts.choice_id, facts.option_id) };
    }
  }
  const at = new Map(book.lines.map((e, i) => [e.line.request_id, i]));
  for (const entry of Array.isArray(detail.narration) ? detail.narration : []) {
    if (!validEntry(entry, viewer, detail.event_id)) continue;
    const i = at.get(entry.line.request_id);
    if (i === undefined) at.set(entry.line.request_id, book.lines.push(entry) - 1);
    else if (revOf(entry) > revOf(book.lines[i])) {
      const { text, source, rev } = entry.line; // the line keeps its place, event and speaker
      book.lines[i] = { ...book.lines[i], line: { ...book.lines[i].line, text, source, rev } };
    }
  }
  book.lines.sort((a, b) => a.line.event_id - b.line.event_id); // stable: same-event lines keep their order
  if (book.lines.length > MAX_LINES) book.lines.splice(1, book.lines.length - MAX_LINES);
  return { viewer, byViewer: { ...state.byViewer, [viewer]: book } };
}

/** "Narrator", or the name of an NPC this viewer can see. */
export function speakerLabel(speaker) {
  if (!speaker || speaker.kind !== "npc") return "Narrator";
  return typeof speaker.name === "string" && speaker.name ? `NPC · ${speaker.name}` : "NPC";
}

/** Rows for the current viewer: `{ id, rev, speaker, npc, beat, text, source }`. The epilogue has its own panel. */
export function chronicleRows(state) {
  const book = own(state.byViewer, state.viewer);
  if (!book) return [];
  return book.lines
    .filter((e) => !(book.resolution && e.beat === "resolution"))
    .map((e) => ({
      id: e.line.request_id,
      rev: revOf(e),
      speaker: speakerLabel(e.speaker),
      npc: Boolean(e.speaker && e.speaker.kind === "npc"),
      beat: own(BEATS, e.beat) || "",
      text: e.line.text,
      source: own(SOURCES, e.line.source) || "unknown",
    }));
}

/**
 * The epilogue, or null before the engine's `resolution` hook. Only the
 * outcome and the public option label are used, never a resolution id.
 */
export function epilogueModel(state) {
  const book = own(state.byViewer, state.viewer);
  if (!book || !book.resolution) return null;
  const kind = own(OUTCOMES, book.resolution.outcome) || { title: "Epilogue", label: "Ended" };
  const told = book.lines.filter((e) => e.beat === "resolution").pop();
  return {
    title: kind.title,
    outcome: kind.label,
    choice: own(book.labels, book.resolution.key) || "",
    text: told ? told.line.text : "",
    source: told ? own(SOURCES, told.line.source) || "unknown" : "",
  };
}

/** Event ids whose object result is told in this detail's narration (so it isn't told twice). */
export function narratedObjectEvents(narration) {
  return (Array.isArray(narration) ? narration : []).filter((e) => e && e.beat === "object_used" && e.line).map((e) => e.line.event_id);
}

// ---------------------------------------------------------------------------
// DOM
// ---------------------------------------------------------------------------

function node(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}

function rowNode(row) {
  const li = node("li", "dm-chron-row");
  const text = node("span", "dm-narration", row.text);
  const source = node("span", "pill tone-warning", row.source);
  li.append(node("span", `pill ${row.npc ? "tone-npc" : "tone-narrator"}`, row.speaker), text);
  if (row.beat) li.append(node("span", "muted", row.beat));
  li.append(source);
  return { rev: row.rev, li, text, source };
}

function renderEpilogue(host, ep) {
  host.hidden = !ep;
  if (!ep) return host.replaceChildren();
  const dl = node("dl", "dm-props");
  dl.append(node("dt", "", "Outcome"), node("dd", "", ep.outcome));
  if (ep.choice) dl.append(node("dt", "", "Engine-confirmed choice"), node("dd", "", ep.choice));
  host.replaceChildren(node("h2", "", ep.title));
  if (ep.text) host.append(node("p", "dm-narration", ep.text), node("span", "pill tone-warning", ep.source));
  host.append(dl);
}

/** Build the panels in `root` and follow `dm:event` on `document`. */
export function mountChronicle(root) {
  let state = emptyChronicle();
  let shown = { viewer: null, ids: [], nodes: new Map() };
  const epilogue = node("section", "card dm-epilogue");
  epilogue.hidden = true;
  const card = node("section", "card dm-chron");
  const list = node("ol", "dm-chron-list");
  list.setAttribute("role", "log");
  list.setAttribute("aria-label", "Narration");
  list.setAttribute("tabindex", "0"); // scrolls by keyboard
  const empty = node("p", "muted");
  card.append(node("h2", "", "Chronicle"), empty, list);

  document.addEventListener("dm:event", (e) => {
    state = applyEvent(state, e.detail);
    if (!state.viewer) return;
    if (!card.parentNode) root.append(epilogue, card); // other panels may share this mount
    const rows = chronicleRows(state);
    const ids = rows.map((r) => r.id);
    // Append when only new rows were added, so a screen reader hears just those.
    const extend = shown.viewer === state.viewer && shown.ids.every((id, i) => id === ids[i]);
    const nodes = extend ? shown.nodes : new Map();
    for (const row of extend ? rows.slice(0, shown.ids.length) : []) {
      const old = nodes.get(row.id);
      if (row.rev <= old.rev) continue;
      old.rev = row.rev; // replaced in place, so the list keeps its scroll position
      old.text.textContent = row.text;
      old.source.textContent = row.source;
    }
    const fresh = extend ? rows.slice(shown.ids.length) : rows;
    for (const row of fresh) nodes.set(row.id, rowNode(row));
    const added = fresh.map((row) => nodes.get(row.id).li);
    if (extend) list.append(...added);
    else list.replaceChildren(...added);
    if (fresh.length) list.scrollTop = list.scrollHeight; // keep the newest line in view
    shown = { viewer: state.viewer, ids, nodes };
    empty.hidden = rows.length > 0;
    empty.textContent = state.viewer === "table" ? "Pick a seat to read its Chronicle." : "Nothing has been narrated yet.";
    renderEpilogue(epilogue, epilogueModel(state));
  });
}

if (typeof document !== "undefined") {
  const root = document.getElementById("dm-chronicle");
  if (root) mountChronicle(root);
}
