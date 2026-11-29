/**
 * DOM for the local tabletop served by `bin/srd-web` (127.0.0.1 only).
 *
 * The launch token arrives in the URL fragment, is kept in memory, and is
 * removed from the address bar. Every API call sends it as a bearer token.
 * Behind the hosted-playtest gateway (#181) the page has no token: the
 * gateway injects the bearer, so calls go out without Authorization.
 * Server text (combat log, names, LLM table talk) is untrusted and is only
 * rendered with textContent through board-view.js helpers.
 */

import { attributionPieces } from "../lib/attribution.js";
import { badge, createBoard, el, notice, paintBoard, paintRoster, svgEl, terrainLegendItems } from "../lib/board-view.js";
import { mountReplayTrace } from "../lib/replay-view.js";
import { mountBuilderView, renderShortRestView } from "./builder-view.js";
import { wantsFeedbackCheck } from "./feedback-model.js";
import { refreshFeedbackPanel } from "./feedback-view.js";
import { createChroniclePanel, renderChroniclePanel } from "./narrator-view.js";
import {
  authHeaders,
  credentialsFor,
  boardModel,
  clickAction,
  downloadName,
  finishActions,
  groupMenu,
  isReplayHash,
  isSingleSeat,
  itemTargetsId,
  itemsTargeting,
  logKind,
  menuBody,
  menuItemDisabledReason,
  moveBodyFromInput,
  newLines,
  newNarrationEntries,
  cancelsNumberBuffer,
  numberKeyAllowed,
  numberKeyHint,
  numberKeyStep,
  KEY_BUFFER_MS,
  RECENT_FEED_DEFAULT_LIMIT,
  reachableSquares,
  readToken,
  recentActionsSinceLastTurn,
  reconcilePickedTarget,
  resolveClickNote,
  seatFallbackSummary,
  sheetAt,
  sheetSections,
  squareAt,
  statusText,
  validateSheet,
  validateState,
} from "./tabletop-model.js";

const POLL_MS = 1000;
const main = document.getElementById("main");
const token = readToken(location.hash);
if (location.hash) history.replaceState(null, "", location.pathname);

fillAttribution();

let state = null;
let lastSeq = 0;
let logHistory = [];
let lastNarrationSeq = 0;
let narrationHistory = [];
let chronicleCollapsed = false;
let recentExpanded = false;
let busy = false;
let pollTimer = 0;
let picked = null;
let pendingMove = null;
let currentClickNote = "";
let builderMounted = false;
let pendingBuilderDraft = null;
let replayHandle = null;
let replayOpen = false;
let sheetOpener = null;
let keyBuffer = "";
let keyTimer = 0;

const ui = buildShell();

function setClickNote(text) {
  currentClickNote = text;
  ui.clickNote.textContent = text;
}

// Without a #token the page may sit behind the hosted-playtest gateway, which adds the bearer itself.
// A local server answers 401 then, and api() shows the "no session token" notice.
boot();

async function boot() {
  const first = await api("GET", "/api/state");
  if (!first) return;
  if (first.body.status === "ready") {
    const started = await api("POST", "/api/start", {});
    if (started) accept(started.body.state, started.body.error);
    return;
  }
  accept(first.body, null);
}

/**
 * @returns {Promise<{ status: number, body: any } | null>} null after showing an error
 */
async function api(method, path, body) {
  const headers = authHeaders(token);
  const init = { method, headers, cache: "no-store", credentials: credentialsFor(token), redirect: "error" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  let res;
  let data;
  try {
    res = await fetch(path, init);
    data = await res.json();
  } catch (err) {
    showError("The local server did not answer.", [err && err.message ? err.message : "Network error"]);
    return null;
  }
  if (res.status === 401 && !token) {
    ui.status.replaceChildren(notice("err", "No session token.", ["Open the full URL that bin/srd-web printed when it started (it ends in #token=…)."]));
    return null;
  }
  if (res.status === 401 || res.status === 403) {
    showError("The server refused this page’s token.", [typeof data.error === "string" ? data.error : `HTTP ${res.status}`, "Reopen the URL bin/srd-web printed."]);
    return null;
  }
  if (res.status === 422 && data && data.state) return { status: res.status, body: data };
  if (!res.ok) {
    showError("That action was refused.", [typeof data.error === "string" ? data.error : `HTTP ${res.status}`]);
    if (res.status === 409) refresh();
    return null;
  }
  return { status: res.status, body: data };
}

async function refresh() {
  const got = await api("GET", `/api/state?since=${lastSeq}&narration_since=${lastNarrationSeq}`);
  if (got) accept(got.body, null);
}

async function send(path, body) {
  if (busy || !state) return;
  busy = true;
  paintControls();
  const got = await api("POST", path, body);
  busy = false;
  if (got) {
    accept(got.body.state, got.body.error, { afterAction: true, actionOutcome: got.body.outcome || null });
  } else {
    pendingMove = null;
    setClickNote("");
    paintControls();
  }
}

/** Validate and apply one state payload. A bad payload clears the board (fail closed). */
function accept(raw, actionError, opts = {}) {
  const checked = validateState(raw);
  window.clearTimeout(pollTimer);
  if (!checked.ok) {
    state = null;
    picked = null;
    pendingMove = null;
    setClickNote("");
    ui.stage.hidden = true;
    showError("The server sent a state this page does not understand, so nothing is shown.", checked.errors);
    return;
  }
  const prevState = state;
  const prevPicked = picked;
  state = checked.state;
  const reconciled = reconcilePickedTarget(picked, state);
  picked = reconciled.id;
  ui.stage.hidden = false;
  const incoming = newLines(state.log, lastSeq);
  appendLog(incoming);
  appendNarration(newNarrationEntries(state.narration || [], lastNarrationSeq));
  if (Number.isInteger(state.narration_next) && state.narration_next > lastNarrationSeq) {
    lastNarrationSeq = state.narration_next;
  }
  const resolvedNote = resolveClickNote({
    prevState,
    nextState: state,
    currentNote: currentClickNote,
    pendingMove,
    incomingLog: incoming,
    actionError,
    actionOutcome: opts.actionOutcome || null,
    afterAction: Boolean(opts.afterAction),
  });
  const nextNote = !resolvedNote && prevPicked && !picked && reconciled.reason ? reconciled.reason : resolvedNote;
  if (opts.afterAction || actionError || state.status !== "running") pendingMove = null;
  setClickNote(nextNote);
  const fallbackLines = seatFallbackSummary(state);
  if (actionError) showError("The engine rejected that action.", [actionError]);
  else if (state.error) showError("The session stopped with an error.", [state.error]);
  else if (state.notice) ui.status.replaceChildren(notice("warn", state.notice, fallbackLines));
  else if (fallbackLines.length) ui.status.replaceChildren(notice("warn", "Live LLM fallback active", fallbackLines));
  else ui.status.replaceChildren();
  paint();
  // Behind the playtest gateway, ask once per change of status whether feedback is owed (#181).
  if (!wantsFeedbackCheck(state)) {
    ui.feedbackBox.hidden = true;
    ui.feedbackBox.replaceChildren();
  } else if (!prevState || prevState.status !== state.status) {
    refreshFeedbackPanel(ui.feedbackBox);
  }
  if (state.status === "running" || state.narration_pending === true) pollTimer = window.setTimeout(refresh, POLL_MS);
}

/** Drop null placeholders before replaceChildren, which would print them as text. */
function present(...nodes) {
  return nodes.filter((n) => n != null);
}

function showError(lead, details) {
  ui.status.replaceChildren(notice("err", lead, details));
}

// ---- layout ----------------------------------------------------------------

function buildShell() {
  const title = el("h1", { text: "Local tabletop" });
  const pills = el("div", { class: "rp-badges tt-pills" });
  const saveBtn = el("button", { type: "button", class: "btn", text: "Save checkpoint" });
  const quitBtn = el("button", { type: "button", class: "btn", text: "Quit" });
  const resumeBtn = el("button", { type: "button", class: "btn primary", text: "Resume from checkpoint" });
  const editBuilderBtn = el("button", { type: "button", class: "btn", text: "Edit & Rerun" });
  const exportBtn = el("button", { type: "button", class: "btn primary", text: "Export trace" });
  const tools = el("div", { class: "rp-row tt-tools" }, [saveBtn, quitBtn, resumeBtn, editBuilderBtn, exportBtn]);
  const head = el("div", { class: "tt-head" }, [el("div", {}, [title, pills]), tools]);

  const status = el("div", { class: "rp-status", "aria-live": "polite" });

  const boardBox = el("div", { class: "g-canvas tt-board" });
  const legend = el("p", { class: "legend" });
  legend.append(
    el("span", {}, [el("i", { class: "rp-sw-party" }), " Party"]),
    el("span", {}, [el("i", { class: "rp-sw-enemy" }), " Enemies"]),
    el("span", {}, [el("i", { class: "tt-sw-reach" }), " Reachable this turn"]),
    el("span", { text: "Click a square to move, or a combatant to target it." }),
  );
  const clickNote = el("p", { class: "hint tt-click", "aria-live": "polite" });
  const targets = el("div", { class: "panel pad tt-targets" });
  targets.hidden = true;

  const moveX = el("input", { type: "number", step: "5", inputmode: "numeric", class: "tt-num", "aria-label": "Move to x (ft)" });
  const moveY = el("input", { type: "number", step: "5", inputmode: "numeric", class: "tt-num", "aria-label": "Move to y (ft)" });
  const moveBtn = el("button", { type: "button", class: "btn", text: "Move" });
  const moveRow = el("div", { class: "rp-row tt-move" }, [el("span", { text: "Move to x" }), moveX, el("span", { text: "y" }), moveY, moveBtn]);

  const reroll = el("div", { class: "notice info tt-reroll" });
  reroll.hidden = true;
  const menuBox = el("div", { class: "tt-menu" });
  const keyHint = el("p", { class: "hint tt-keyhint", "aria-live": "polite" });

  const sayInput = el("input", { type: "text", maxlength: "300", class: "tt-text", "aria-label": "Say to your side", placeholder: "Say something to your side (sent with your next action)" });
  const sayBtn = el("button", { type: "button", class: "btn", text: "Say" });
  const sayRow = el("div", { class: "rp-row tt-say" }, [sayInput, sayBtn]);

  const nlInput = el("input", { type: "text", maxlength: "300", class: "tt-text", "aria-label": "Order in plain English", placeholder: "Plain-English order, e.g. “shoot the nearest goblin”" });
  const nlBtn = el("button", { type: "button", class: "btn", text: "Send order" });
  const nlRow = el("div", { class: "rp-row tt-nl" }, [nlInput, nlBtn]);
  nlRow.hidden = true;

  const left = el("div", { class: "rp-left" }, [boardBox, legend, clickNote, targets, reroll, el("h2", { class: "sec-h", text: "Legal actions" }), keyHint, menuBox, moveRow, sayRow, nlRow]);

  const me = el("div", { class: "panel pad tt-me" });
  const recentBox = el("section", { class: "panel pad tt-recent", "aria-label": "Since your last turn", "aria-live": "polite" });
  recentBox.hidden = true;
  const roster = el("div", { class: "rp-roster" });
  const chroniclePanel = createChroniclePanel({
    onToggle: () => {
      chronicleCollapsed = !chronicleCollapsed;
      paintChronicle();
    },
  });
  const talk = el("ul", { class: "tt-talk" });
  const log = el("ol", { class: "rp-log panel tt-log", "aria-label": "Combat log" });
  const right = el("div", { class: "rp-right" }, [
    el("h2", { class: "sec-h", text: "Status" }),
    me,
    recentBox,
    roster,
    chroniclePanel.root,
    el("h2", { class: "sec-h", text: "Table talk" }),
    talk,
    el("h2", { class: "sec-h", text: "Combat log" }),
    log,
  ]);
  const finishBox = el("section", { class: "panel pad tt-finish", "aria-label": "Finished run actions" });
  finishBox.hidden = true;
  const feedbackBox = el("div", { class: "tt-feedback-box" });
  feedbackBox.hidden = true;
  const replayBox = el("section", { class: "tt-replay", "aria-label": "Match replay" });
  replayBox.hidden = true;
  const builderBox = el("div", { class: "bld-host" });
  builderBox.hidden = true;
  const restBox = el("div", { class: "bld-host" });
  restBox.hidden = true;
  const combatStage = el("div", { class: "rp-main" }, [left, right]);
  const stage = el("div", { class: "tt-stage" }, [finishBox, feedbackBox, replayBox, builderBox, restBox, combatStage]);
  const sheet = el("dialog", { class: "panel tt-sheet", "aria-labelledby": "tt-sheet-title" });
  main.replaceChildren(head, status, stage, sheet);

  saveBtn.addEventListener("click", () => send("/api/save", { decision: state && state.decision }));
  quitBtn.addEventListener("click", () => send("/api/quit", { decision: state && state.decision }));
  resumeBtn.addEventListener("click", () => send("/api/start", {}));
  editBuilderBtn.addEventListener("click", editBuilder);
  exportBtn.addEventListener("click", exportTrace);
  moveBtn.addEventListener("click", () => {
    const got = moveBodyFromInput(moveX.value, moveY.value, state && state.decision);
    if (!got.ok) {
      showError("Can’t move there.", [got.error]);
      return;
    }
    if (state && state.view && state.view.self) {
      pendingMove = {
        actorId: state.view.self.id,
        from: { x: state.view.self.position.x, y: state.view.self.position.y },
        to: { x: got.body.x, y: got.body.y },
      };
      setClickNote(`Moving to (${got.body.x}, ${got.body.y})…`);
    }
    send("/api/action", got.body);
  });
  sayBtn.addEventListener("click", sendSay);
  sayInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") sendSay();
  });
  nlBtn.addEventListener("click", sendNl);
  nlInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") sendNl();
  });

  function sendSay() {
    const text = sayInput.value.trim();
    if (!text) return;
    sayInput.value = "";
    send("/api/action", { kind: "say", text, decision: state && state.decision });
  }
  function sendNl() {
    const text = nlInput.value.trim();
    if (!text) return;
    nlInput.value = "";
    send("/api/nl", { text, decision: state && state.decision });
  }

  sheet.addEventListener("close", () => {
    if (sheetOpener && document.contains(sheetOpener)) sheetOpener.focus();
    sheetOpener = null;
  });
  return { title, pills, saveBtn, quitBtn, resumeBtn, editBuilderBtn, exportBtn, status, stage, finishBox, feedbackBox, replayBox, builderBox, restBox, combatStage, boardBox, legend, clickNote, targets, reroll, menuBox, moveRow, moveBtn, moveX, moveY, sayRow, sayBtn, sayInput, nlRow, nlBtn, nlInput, me, recentBox, roster, chroniclePanel, talk, log, sheet, keyHint };
}

// ---- painting ----------------------------------------------------------------

function paint() {
  const s = state;
  ui.title.textContent = s.scenario && s.scenario.name ? s.scenario.name : "Local tabletop";
  document.title = `${ui.title.textContent} · Local tabletop · 5e 2024 SRD Agent Pack`;
  ui.pills.replaceChildren(
    ...present(
      el("span", { class: `pill tt-st-${s.status}`, text: statusText(s) }),
      s.view ? el("span", { class: "pill", text: `Round ${s.view.round}` }) : null,
      el("span", { class: "pill", text: `Seat: ${s.seat || "default"}` }),
      s.status !== "builder" && s.human_reactions ? el("span", { class: "pill", text: `Reactions: ${s.human_reactions}` }) : null,
    ),
  );
  if (s.result) {
    ui.pills.append(
      el("span", { class: "pill full", text: `Winner: ${String(s.result.winner)}` }),
      el("span", { class: "pill", text: `${String(s.result.rounds)} rounds · ${String(s.result.actions)} actions` }),
    );
    if (typeof s.result.composite_score === "number") ui.pills.append(el("span", { class: "pill", text: `Score ${s.result.composite_score}` }));
    if (s.trace_written) {
      ui.pills.append(el("span", { class: "pill full", text: s.trace_autosaved ? "Trace auto-saved" : "Trace written (--out-trace)" }));
    }
  }
  if (s.checkpoint_written) ui.pills.append(el("span", { class: "pill", text: "Checkpoint saved" }));
  if (s.build_written) ui.pills.append(el("span", { class: "pill", text: "Build saved (--save-build)" }));
  const isBuilder = s.status === "builder";
  const isShortRest = s.status === "short_rest";
  const finish = finishActions(s);
  if (!finish && replayOpen) disposeLocalReplay({ updateHash: true });
  ui.finishBox.hidden = !finish || replayOpen;
  ui.replayBox.hidden = !replayOpen;
  ui.builderBox.hidden = !isBuilder;
  ui.restBox.hidden = !isShortRest;
  ui.combatStage.hidden = isBuilder || isShortRest || replayOpen;
  if (finish && !replayOpen) paintFinish(finish);
  if (isBuilder) {
    if (!builderMounted) {
      builderMounted = true;
      const initialDraft = pendingBuilderDraft;
      pendingBuilderDraft = null;
      mountBuilderView(ui.builderBox, {
        api,
        initialDraft,
        exportBuild,
        onLaunched: (nextState, err) => {
          builderMounted = false;
          logHistory = [];
          narrationHistory = [];
          recentExpanded = false;
          ui.log.replaceChildren();
          accept(nextState, err, { afterAction: true });
        },
      });
    }
    paintControls();
    return;
  }
  builderMounted = false;
  if (isShortRest) {
    renderShortRestView(ui.restBox, s, {
      busy,
      onSubmit: (takeRest, plan) => send("/api/short-rest", { take_rest: takeRest, plan }),
      onOpenSheet: openSheet,
    });
    paintControls();
    return;
  }
  if (replayOpen) {
    paintControls();
    return;
  }
  paintBoardAndStatus();
  paintControls();
}

function paintFinish(finish) {
  const actionsRow = el("div", { class: "rp-row tt-finish-actions" });
  for (const act of finish.actions) {
    const cls = act.id === "replay" ? "btn primary" : "btn";
    const b = el("button", { type: "button", class: cls, text: act.label });
    b.disabled = busy || !act.enabled;
    if (act.id === "export") b.addEventListener("click", exportTrace);
    else if (act.id === "replay") b.addEventListener("click", openReplay);
    else if (act.id === "play_again") b.addEventListener("click", playAgain);
    else if (act.id === "edit_builder") b.addEventListener("click", editBuilder);
    actionsRow.append(b);
  }
  ui.finishBox.replaceChildren(
    el("div", { class: "tt-finish-head" }, [
      el("div", {}, present(
        el("h2", { class: "sec-h", text: finish.title }),
        finish.summary ? el("p", { class: "hint", text: finish.summary }) : null,
      )),
      actionsRow,
    ]),
  );
}

function paintBoardAndStatus() {
  const view = state.view;
  paintRecentFeed();
  paintChronicle();
  if (!view) {
    ui.boardBox.replaceChildren(el("p", { class: "hint pad", text: "The board appears when a seat you control is up." }));
    ui.me.replaceChildren(el("p", { class: "hint", text: "No seat to show yet." }));
    ui.roster.replaceChildren();
    ui.talk.replaceChildren();
    return;
  }
  const model = boardModel(view, state.party_info);
  const live = state.status === "awaiting_input";
  const reach = live ? reachableSquares(view, model.bounds) : [];
  const { svg, layer } = createBoard(model.bounds, { bounds: model.battlefieldBounds, terrain: model.terrain });
  svg.setAttribute("class", "rp-board tt-svg");
  svg.setAttribute("aria-label", `Tactical grid around ${view.self.name}. Use the action list or the Move form below to act with the keyboard.`);
  const reachLayer = svgEl("g", { class: "tt-reach" });
  for (const sq of reach) reachLayer.append(svgEl("rect", { x: sq.x + 0.2, y: sq.y + 0.2, width: 4.6, height: 4.6, rx: 0.4 }));
  svg.insertBefore(reachLayer, layer);
  paintBoard(layer, model.frame, null, model.roster);
  ui.legend.replaceChildren(
    el("span", {}, [el("i", { class: "rp-sw-party" }), " Party"]),
    el("span", {}, [el("i", { class: "rp-sw-enemy" }), " Enemies"]),
    el("span", {}, [el("i", { class: "tt-sw-reach" }), " Reachable this turn"]),
    ...terrainLegendItems(model.battlefieldBounds, model.terrain),
    el("span", { text: state.party_info && Object.keys(state.party_info).length
      ? "Click a square to move, an enemy to target it, or a party member for their sheet."
      : "Click a square to move, or a combatant to target it." }),
  );
  if (picked) {
    const u = model.frame.units.find((x) => x.id === picked);
    if (u) layer.append(svgEl("rect", { class: "tt-pick", x: Math.floor(u.x / 5) * 5 + 0.1, y: Math.floor(u.y / 5) * 5 + 0.1, width: 4.8, height: 4.8, rx: 0.6 }));
  }
  svg.addEventListener("click", (event) => onBoardClick(svg, event, reach));
  ui.boardBox.replaceChildren(svg);

  paintMe(view);
  paintRoster(ui.roster, model.frame, model.roster, { onSelect: openSheet });
  ui.talk.replaceChildren(
    ...(view.table_talk.length
      ? view.table_talk.slice(-8).map((m) => el("li", {}, [el("b", { text: `R${String(m.round)} ${m.actor_name}: ` }), el("q", { text: m.message })]))
      : [el("li", { class: "hint", text: "Nothing said yet." })]),
  );
}

function paintMe(view) {
  const me = view.self;
  const r = me.resources;
  const tags = el("div", { class: "rp-tags" });
  for (const [on, label] of [[r.action, "Action"], [r.bonus_action, "Bonus action"], [r.reaction, "Reaction"]]) tags.append(badge(label, on ? "fx" : "bad"));
  if (r.surge_action) tags.append(badge("Action Surge Ready", "on"));
  if (r.attacks_remaining > 0) tags.append(badge(`Attacks left: ${r.attacks_remaining}`, "on"));
  if (me.heroic_inspiration) tags.append(badge("Heroic Inspiration", "on"));
  if (me.reaction_policy) tags.append(badge(`Reactions: ${me.reaction_policy}`, me.reaction_policy === "none" ? "bad" : "fx"));
  const classRes = me.class_resources && typeof me.class_resources === "object" ? me.class_resources : {};
  const RES_LABELS = {
    second_wind: "Second Wind",
    action_surge: "Action Surge",
    lay_on_hands: "Lay on Hands",
    channel_divinity: "Channel Divinity",
    arcane_recovery: "Arcane Recovery",
  };
  for (const [k, info] of Object.entries(classRes)) {
    if (!info || typeof info !== "object") continue;
    const label = RES_LABELS[k] || k.replaceAll("_", " ");
    const unit = k === "lay_on_hands" ? " HP" : "";
    tags.append(badge(`${label} ${info.remaining}/${info.max}${unit}`, info.remaining > 0 ? "fx" : "bad"));
  }
  if (me.hit_dice && typeof me.hit_dice === "object") {
    tags.append(badge(`Hit Dice ${me.hit_dice.remaining}/${me.hit_dice.max} d${me.hit_dice.die}`, "fx"));
  }
  for (const c of me.conditions) tags.append(badge(c, "bad"));
  if (me.concentration) tags.append(badge(`Concentrating: ${me.concentration}`, "conc"));
  const slots = Object.entries(me.slots || {}).map(([lvl, n]) => `L${lvl}: ${n}`).join(" · ");
  ui.me.replaceChildren(
    ...present(
    el("div", { class: "rp-ut" }, [el("b", { text: me.name }), el("span", { class: "idc", text: `(${me.position.x}, ${me.position.y})` })]),
    state.party_info && state.party_info[me.id] ? el("div", { class: "rp-sub", text: state.party_info[me.id].label }) : null,
    el("p", { class: "tt-stats", text: `HP ${me.hp}/${me.hp_max}${me.temp_hp ? ` (+${me.temp_hp} temp)` : ""} · AC ${me.ac} · Move ${me.movement_remaining_ft}/${me.speed_ft} ft` }),
    slots ? el("p", { class: "hint", text: `Spell slots ${slots}` }) : null,
    tags,
    view.retry_feedback ? el("p", { class: "hint tt-retry", text: `Retry: ${view.retry_feedback}` }) : null,
    ),
  );
}

function paintControls() {
  const s = state;
  const live = !!s && s.status === "awaiting_input" && !busy;
  const f = s ? s.features : { nl: false, save: false, resume: false };
  ui.saveBtn.hidden = !f.save;
  ui.saveBtn.disabled = !live;
  ui.quitBtn.disabled = !live;
  ui.resumeBtn.hidden = !f.resume;
  ui.resumeBtn.disabled = busy;
  ui.editBuilderBtn.hidden = !f.edit_builder || !s || s.status === "finished" || replayOpen;
  ui.editBuilderBtn.disabled = busy;
  ui.exportBtn.hidden = !s || s.status === "finished" || replayOpen;
  ui.exportBtn.disabled = !s || s.status !== "finished";
  ui.nlRow.hidden = !f.nl;
  for (const c of [ui.moveBtn, ui.moveX, ui.moveY, ui.sayBtn, ui.sayInput, ui.nlBtn, ui.nlInput]) c.disabled = !live;

  const menu = live ? s.menu : [];
  if (!menu.length) clearKeyBuffer();
  ui.keyHint.textContent = numberKeyHint(menu.length, keyBuffer);
  ui.menuBox.replaceChildren();
  if (!menu.length) {
    ui.menuBox.append(el("p", { class: "hint", text: busy ? "Waiting for the engine…" : s && s.status === "running" ? "AI seats are acting…" : "No actions right now." }));
  }
  for (const group of groupMenu(menu)) {
    const list = el("div", { class: "tt-group" }, [el("h3", { text: group.title })]);
    for (const item of group.items) {
      list.append(menuButton(item, {
        highlight: Boolean(picked && itemTargetsId(item, picked)),
        disabledReason: menuItemDisabledReason(item, s.view),
      }));
    }
    ui.menuBox.append(list);
  }
  const rerollItem = menu.find((m) => m.intent.type === "reroll");
  ui.reroll.hidden = !rerollItem;
  if (rerollItem) {
    const btn = el("button", { type: "button", class: "btn primary", text: "Spend Heroic Inspiration" });
    btn.addEventListener("click", () => send("/api/action", { kind: "reroll", decision: s.decision }));
    ui.reroll.replaceChildren(el("div", {}, [el("b", { text: rerollItem.label }), el("p", { class: "hint", text: rerollItem.summary })]), btn);
  }
  paintTargets();
}

function menuButton(item, { highlight = false, disabledReason = null } = {}) {
  const cls = `btn tt-item cat-${item.category}${highlight ? " tt-targeted" : ""}`;
  const b = el("button", { type: "button", class: cls, title: disabledReason || item.summary });
  b.append(el("span", { class: "tt-n", text: String(item.index) }), el("span", { text: item.label }));
  if (disabledReason) {
    b.disabled = true;
  } else {
    b.addEventListener("click", () => send("/api/action", menuBody(item, state.decision)));
  }
  return b;
}

function paintTargets() {
  if (!picked || !state || state.status !== "awaiting_input" || busy) {
    ui.targets.hidden = true;
    return;
  }
  const view = state.view;
  const all = [view.self, ...view.allies, ...view.enemies];
  const who = all.find((u) => u.id === picked);
  const items = itemsTargeting(state.menu, picked);
  if (!who || !items.length) {
    ui.targets.hidden = true;
    return;
  }
  const close = el("button", { type: "button", class: "btn ghost", text: "Cancel" });
  close.addEventListener("click", () => {
    picked = null;
    paint();
  });
  ui.targets.replaceChildren(
    el("div", { class: "rp-ut" }, [el("b", { text: `Act on ${who.name}` }), close]),
    ...items.map((item) => menuButton(item, { disabledReason: menuItemDisabledReason(item, view) })),
  );
  ui.targets.hidden = false;
}

function onBoardClick(svg, event, reach) {
  if (!state || !state.view) return;
  const ctm = svg.getScreenCTM();
  if (!ctm) return;
  const pt = new DOMPoint(event.clientX, event.clientY).matrixTransform(ctm.inverse());
  const sq = squareAt(pt.x, pt.y);
  // A party token opens its read-only sheet; it never moves or targets (#335).
  const sheetId = sheetAt(state.view, state.party_info, sq);
  if (sheetId) {
    openSheet(sheetId);
    return;
  }
  if (state.status !== "awaiting_input" || busy) return;
  const act = clickAction(state.view, state.menu, sq, reach);
  if (act.type === "move") {
    pendingMove = {
      actorId: state.view.self.id,
      from: { x: state.view.self.position.x, y: state.view.self.position.y },
      to: { x: sq.x, y: sq.y },
    };
    setClickNote(`Moving to (${sq.x}, ${sq.y})…`);
    send("/api/action", { ...act.body, decision: state.decision });
  } else if (act.type === "targets") {
    picked = act.id;
    setClickNote(`${act.items.length} legal ${act.items.length === 1 ? "action" : "actions"} on ${act.name}.`);
    paint();
  } else {
    picked = null;
    setClickNote(act.reason);
    paint();
  }
}

// ---- number keys pick Legal Actions rows (#345) --------------------------------

function clearKeyBuffer() {
  window.clearTimeout(keyTimer);
  keyBuffer = "";
}

function keyCtx(el) {
  const node = el instanceof HTMLElement ? el : null;
  return {
    activeTag: node ? node.tagName : "",
    editable: node ? node.isContentEditable : false,
    dialogOpen: ui.sheet.open || !!document.querySelector("dialog[open]"),
    status: state ? state.status : "",
    busy,
    menuLength: state && state.menu ? state.menu.length : 0,
  };
}

function chooseByNumber(n) {
  clearKeyBuffer();
  // #113 MF1: re-check right before sending; focus or a dialog may have changed since the key press.
  if (!numberKeyAllowed(keyCtx(document.activeElement))) {
    paintControls();
    return;
  }
  const item = state && state.menu ? state.menu.find((m) => m.index === n) : null;
  const disabledReason = item ? menuItemDisabledReason(item, state.view) : null;
  if (disabledReason) {
    setClickNote(disabledReason);
    paintControls();
  } else if (item) {
    send("/api/action", menuBody(item, state.decision)); // same as clicking that row
  } else {
    paintControls();
  }
}

function cancelKeyBuffer(kind, target) {
  if (!keyBuffer) return;
  const node = target instanceof HTMLElement ? target : null;
  if (cancelsNumberBuffer(kind, { targetTag: node ? node.tagName : "", editable: node ? node.isContentEditable : false })) {
    clearKeyBuffer();
    ui.keyHint.textContent = numberKeyHint(state && state.menu ? state.menu.length : 0, "");
  }
}

document.addEventListener("focusin", (event) => cancelKeyBuffer("focusin", event.target));
document.addEventListener("pointerdown", (event) => cancelKeyBuffer("pointerdown", event.target), true);

document.addEventListener("keydown", (event) => {
  if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
  if (!numberKeyAllowed(keyCtx(event.target))) {
    if (keyBuffer) clearKeyBuffer();
    return;
  }
  const step = numberKeyStep(keyBuffer, event.key, state.menu.length);
  window.clearTimeout(keyTimer);
  keyBuffer = step.buffer;
  if (step.handled) event.preventDefault();
  if (step.choose !== null) {
    chooseByNumber(step.choose);
    return;
  }
  if (step.wait) {
    keyTimer = window.setTimeout(() => {
      const n = Number(keyBuffer);
      if (n) chooseByNumber(n);
    }, KEY_BUFFER_MS);
  }
  ui.keyHint.textContent = numberKeyHint(state.menu.length, keyBuffer);
});

// ---- character sheet (read-only, #335) ---------------------------------------

/** Fetch and show one party PC's sheet. GET only: it never changes the game or the trace. */
async function openSheet(id) {
  cancelKeyBuffer("dialog-open", null); // #113 MF1
  sheetOpener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const dlg = ui.sheet;
  const closeBtn = el("button", { type: "button", class: "btn ghost", text: "Close" });
  closeBtn.addEventListener("click", () => dlg.close());
  const head = (title) => el("div", { class: "rp-ut tt-sheet-head" }, [el("h2", { id: "tt-sheet-title", text: title }), closeBtn]);
  dlg.replaceChildren(head("Character sheet"), el("p", { class: "hint", text: "Loading…" }));
  if (!dlg.open) dlg.showModal();
  closeBtn.focus();
  let res;
  let data;
  try {
    res = await fetch(`/api/sheet?id=${encodeURIComponent(id)}`, {
      method: "GET",
      headers: authHeaders(token),
      cache: "no-store",
      credentials: credentialsFor(token),
      redirect: "error",
    });
    data = await res.json();
  } catch (err) {
    dlg.replaceChildren(head("Character sheet"), notice("err", "The local server did not answer.", [err && err.message ? err.message : "Network error"]));
    return;
  }
  const problems = res.ok ? validateSheet(data) : [typeof data.error === "string" ? data.error : `HTTP ${res.status}`];
  if (problems.length) {
    dlg.replaceChildren(head("Character sheet"), notice("err", "No sheet to show.", problems));
    return;
  }
  const body = el("div", { class: "tt-sheet-body" });
  for (const sec of sheetSections(data)) {
    const dl = el("dl", { class: "tt-sheet-dl" });
    for (const row of sec.rows) dl.append(el("dt", { text: row.label }), el("dd", { text: row.value }));
    body.append(el("section", {}, [el("h3", { text: sec.title }), dl]));
  }
  dlg.replaceChildren(head(`${data.name} · ${data.label}`), el("p", { class: "hint", text: "Read-only. Press Esc to close. ● = proficient." }), body);
  closeBtn.focus();
}

function paintRecentFeed() {
  if (!state || state.status === "builder" || state.status === "short_rest") {
    ui.recentBox.hidden = true;
    return;
  }
  const single = isSingleSeat(state.seat);
  const feed = recentActionsSinceLastTurn(logHistory, {
    seat: state.seat,
    activeActorName: state.view && state.view.self ? state.view.self.name : null,
    fallbackEvents: state.view ? state.view.recent_events : null,
    expanded: recentExpanded,
  });
  // Always show in single-seat mode; in multi-seat mode show once other seats have acted.
  if (!single && feed.total === 0) {
    ui.recentBox.hidden = true;
    return;
  }
  ui.recentBox.hidden = false;
  const heading = el("h3", {
    class: "tt-recent-h",
    text: feed.total ? `Since your last turn (${feed.total})` : "Since your last turn",
  });
  const controls = el("div", { class: "rp-row tt-recent-ctrls" });
  if (feed.hiddenCount > 0 || (recentExpanded && feed.total > RECENT_FEED_DEFAULT_LIMIT)) {
    const toggleBtn = el("button", {
      type: "button",
      class: "btn ghost tt-recent-btn",
      text: recentExpanded ? "Show fewer" : `Show all (${feed.total})`,
    });
    toggleBtn.addEventListener("click", () => {
      recentExpanded = !recentExpanded;
      paintRecentFeed();
    });
    controls.append(toggleBtn);
  }
  const head = el("div", { class: "tt-recent-head" }, [heading, controls]);
  const list = el("ul", { class: recentExpanded ? "tt-recent-list is-expanded" : "tt-recent-list" });
  if (!feed.visible.length) {
    list.append(el("li", { class: "hint", text: "No other seats have acted yet since your last turn." }));
  } else {
    for (const item of feed.visible) {
      const meta = item.actorName
        ? `${item.round != null ? `R${item.round} · ` : ""}${item.actorName}`
        : null;
      const li = el("li", { class: `tt-recent-item k-${item.kind}` });
      if (meta) li.append(el("span", { class: "tt-recent-meta", text: meta }), " ");
      if (item.kind === "talk") li.append(el("q", { text: item.text }));
      else li.append(el("span", { text: item.text }));
      list.append(li);
    }
  }
  ui.recentBox.replaceChildren(head, list);
}

function paintChronicle() {
  const enabled = Boolean(state && state.features && state.features.narrator);
  renderChroniclePanel(ui.chroniclePanel, {
    enabled,
    dmStyle: state ? state.dm_style : null,
    entries: narrationHistory,
    pending: Boolean(state && state.narration_pending),
    collapsed: chronicleCollapsed,
  });
}

function appendNarration(entries) {
  if (!entries.length) return;
  for (const entry of entries) narrationHistory.push(entry);
  if (narrationHistory.length > 500) narrationHistory = narrationHistory.slice(-500);
  lastNarrationSeq = entries[entries.length - 1].seq;
}

function appendLog(lines) {
  if (!lines.length) return;
  for (const line of lines) {
    if (!line.text.trim()) continue;
    logHistory.push({ seq: line.seq, text: line.text });
    const kind = logKind(line.text);
    const li = el("li", { class: `tt-l k-${kind}` });
    if (kind === "talk") li.append(el("q", { text: line.text.trim() }));
    else li.textContent = line.text.trim();
    ui.log.append(li);
  }
  if (logHistory.length > 1500) logHistory = logHistory.slice(-1500);
  lastSeq = lines[lines.length - 1].seq;
  while (ui.log.childElementCount > 1500) ui.log.firstElementChild.remove();
  ui.log.scrollTop = ui.log.scrollHeight;
}

async function exportTrace() {
  let res;
  try {
    res = await fetch("/api/trace", { headers: authHeaders(token), cache: "no-store", credentials: credentialsFor(token) });
  } catch {
    showError("The local server did not answer.", []);
    return;
  }
  if (!res.ok) {
    showError("No trace to export yet.", [`HTTP ${res.status}`]);
    return;
  }
  const blob = await res.blob();
  const url = URL.createObjectURL(new Blob([blob], { type: "application/json" }));
  const a = el("a", { href: url, download: downloadName(res.headers.get("Content-Disposition")) });
  document.body.append(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 10000);
}

function disposeLocalReplay({ updateHash = false } = {}) {
  if (replayHandle) {
    replayHandle.dispose();
    replayHandle = null;
  }
  replayOpen = false;
  ui.replayBox.replaceChildren();
  if (updateHash && isReplayHash(location.hash)) {
    history.replaceState(null, "", location.pathname);
  }
}

async function openReplay() {
  if (busy || !state || state.status !== "finished") return;
  let res;
  let trace;
  try {
    res = await fetch("/api/trace", {
      headers: authHeaders(token),
      cache: "no-store",
      credentials: credentialsFor(token),
      redirect: "error",
    });
    if (!res.ok) {
      showError("No trace to replay yet.", [`HTTP ${res.status}`]);
      return;
    }
    trace = await res.json();
  } catch {
    showError("The local server did not answer.", []);
    return;
  }
  disposeLocalReplay({ updateHash: false });
  const stage = el("div", { class: "rp-stage" });
  const name = downloadName(res.headers.get("Content-Disposition"));
  const handle = mountReplayTrace(stage, trace, { name });
  if (!handle.ok) {
    showError("This trace can’t be replayed.", handle.errors);
    return;
  }
  replayHandle = handle;
  replayOpen = true;
  const backBtn = el("button", { type: "button", class: "btn", text: "← Back to finished match" });
  backBtn.addEventListener("click", () => {
    disposeLocalReplay({ updateHash: true });
    if (state) paint();
  });
  const expBtn = el("button", { type: "button", class: "btn", text: "Export trace" });
  expBtn.addEventListener("click", exportTrace);
  const againBtn = el("button", { type: "button", class: "btn primary", text: "Play again" });
  againBtn.disabled = Boolean(state.features && state.features.restart === false);
  againBtn.addEventListener("click", playAgain);
  const barButtons = [backBtn, expBtn, againBtn];
  if (state.features && state.features.edit_builder) {
    const editBtn = el("button", { type: "button", class: "btn", text: "Edit & Rerun" });
    editBtn.addEventListener("click", editBuilder);
    barButtons.push(editBtn);
  }
  const bar = el("div", { class: "panel pad rp-row tt-replay-bar" }, barButtons);
  ui.replayBox.replaceChildren(bar, stage);
  if (!isReplayHash(location.hash)) {
    history.pushState(null, "", "#/replay");
  }
  paint();
}

async function playAgain() {
  if (busy || !state) return;
  disposeLocalReplay({ updateHash: true });
  picked = null;
  pendingMove = null;
  logHistory = [];
  narrationHistory = [];
  recentExpanded = false;
  setClickNote("");
  ui.log.replaceChildren();
  await send("/api/restart", {});
}

async function editBuilder() {
  if (busy || !state) return;
  disposeLocalReplay({ updateHash: true });
  busy = true;
  picked = null;
  pendingMove = null;
  logHistory = [];
  narrationHistory = [];
  recentExpanded = false;
  setClickNote("");
  paintControls();
  const got = await api("POST", "/api/builder/edit", {});
  busy = false;
  if (got && got.body && got.body.state) {
    builderMounted = false;
    pendingBuilderDraft = got.body.builder_state || null;
    ui.log.replaceChildren();
    accept(got.body.state, got.body.error, { afterAction: true });
  } else {
    paintControls();
  }
}

async function exportBuild(payload, fallbackName) {
  let res;
  try {
    res = await fetch("/api/builder/export", {
      method: "POST",
      headers: {
        ...authHeaders(token),
        "Content-Type": "application/json",
      },
      body: JSON.stringify(payload),
      cache: "no-store",
      credentials: credentialsFor(token),
      redirect: "error",
    });
  } catch (err) {
    showError("The local server did not answer.", [err && err.message ? err.message : "Network error"]);
    return { ok: false, filename: null };
  }
  if (!res.ok) {
    let errText = `HTTP ${res.status}`;
    try {
      const data = await res.json();
      if (data && typeof data.error === "string") errText = data.error;
    } catch {
      // ignore non-JSON error body
    }
    showError("Could not export custom build.", [errText]);
    return { ok: false, filename: null };
  }
  const filename = downloadName(res.headers.get("Content-Disposition"), fallbackName || "custom-build.json");
  const blob = await res.blob();
  const url = URL.createObjectURL(new Blob([blob], { type: "application/json" }));
  const a = el("a", { href: url, download: filename });
  document.body.append(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 10000);
  return { ok: true, filename };
}

window.addEventListener("hashchange", () => {
  if (replayOpen && !isReplayHash(location.hash)) {
    disposeLocalReplay({ updateHash: false });
    if (state) paint();
  } else if (!replayOpen && isReplayHash(location.hash) && state && state.status === "finished") {
    openReplay();
  }
});

function fillAttribution() {
  const box = document.getElementById("attribution");
  if (!box) return;
  box.replaceChildren();
  for (const piece of attributionPieces()) {
    if (piece.type === "url") box.append(el("a", { href: piece.value, rel: "noopener noreferrer", text: piece.value }));
    else box.append(document.createTextNode(piece.value));
  }
}
