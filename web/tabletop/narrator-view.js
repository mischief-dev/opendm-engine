/**
 * DM Chronicle panel for the local browser tabletop (`bin/srd-web`).
 *
 * Strictly plain DOM (`el`, `badge`, `textContent` only). Zero HTML injection,
 * zero inline styles, zero browser storage, and zero external URLs.
 */

import { badge, el } from "../lib/board-view.js";

const KIND_LABELS = {
  scene: "Scene",
  action: "Action",
  rest: "Short Rest",
  finish: "Epilogue",
};

const STYLE_LABELS = {
  classic: "Classic",
  terse: "Terse",
  cinematic: "Cinematic",
};

/** Human-readable label for a narration entry kind. */
export function kindLabel(kind) {
  return Object.hasOwn(KIND_LABELS, kind) ? KIND_LABELS[kind] : String(kind || "");
}

/** Human-readable label for a DM style preset. */
export function styleLabel(style) {
  return Object.hasOwn(STYLE_LABELS, style) ? STYLE_LABELS[style] : String(style || "");
}

/** Compact metadata label for one narration entry (e.g. "Room 1 · Round 2"). */
export function formatNarrationMeta(entry) {
  if (!entry || typeof entry !== "object") return "";
  const parts = [];
  if (Number.isInteger(entry.room_index)) {
    parts.push(`Room ${entry.room_index + 1}`);
  }
  if (entry.kind === "rest") {
    parts.push("Short Rest");
  } else if (entry.kind === "finish") {
    parts.push("Epilogue");
  } else if (Number.isInteger(entry.round)) {
    parts.push(`Round ${entry.round}`);
  } else if (entry.kind) {
    parts.push(kindLabel(entry.kind));
  }
  return parts.join(" · ");
}

/** Build the DM Chronicle panel DOM shell. Hidden until narrator mode is active. */
export function createChroniclePanel({ onToggle } = {}) {
  const title = el("h3", { class: "tt-chronicle-h", text: "DM Chronicle" });
  const stylePill = el("span", { class: "pill tt-chron-style" });
  stylePill.hidden = true;
  const pendingPill = el("span", { class: "pill tt-chron-pending", text: "Narrating…" });
  pendingPill.hidden = true;
  const toggleBtn = el("button", {
    type: "button",
    class: "btn ghost tt-chronicle-btn",
    text: "Collapse",
    "aria-expanded": "true",
  });
  if (typeof onToggle === "function") {
    toggleBtn.addEventListener("click", () => onToggle());
  }
  const head = el("div", { class: "tt-chronicle-head" }, [
    el("div", { class: "rp-row tt-chronicle-title" }, [title, stylePill, pendingPill]),
    toggleBtn,
  ]);
  const list = el("ol", { class: "tt-chronicle-list", "aria-label": "DM Chronicle entries" });
  const root = el(
    "section",
    { class: "panel pad tt-chronicle", "aria-label": "DM Chronicle", "aria-live": "polite" },
    [head, list],
  );
  root.hidden = true;
  return { root, stylePill, pendingPill, toggleBtn, list };
}

/** Update the DM Chronicle panel purely via `textContent` / `el()` / `badge()`. */
export function renderChroniclePanel(panel, { enabled, dmStyle, entries, pending, collapsed }) {
  if (!panel || !panel.root) return;
  panel.root.hidden = !enabled;
  if (!enabled) return;

  if (dmStyle) {
    panel.stylePill.textContent = styleLabel(dmStyle);
    panel.stylePill.hidden = false;
  } else {
    panel.stylePill.textContent = "";
    panel.stylePill.hidden = true;
  }
  panel.pendingPill.hidden = !pending;

  const isCollapsed = Boolean(collapsed);
  panel.toggleBtn.textContent = isCollapsed ? "Expand" : "Collapse";
  panel.toggleBtn.setAttribute("aria-expanded", isCollapsed ? "false" : "true");
  panel.list.hidden = isCollapsed;
  if (isCollapsed) return;

  const rows = Array.isArray(entries) ? entries : [];
  if (!rows.length) {
    panel.list.replaceChildren(
      el("li", { class: "hint tt-chron-empty", text: "The Dungeon Master is setting the scene…" }),
    );
    return;
  }

  const nodes = rows.map((entry) => {
    const kind = String(entry.kind || "action");
    const badgeTone = kind === "finish" ? "on" : kind === "rest" ? "fx" : kind === "scene" ? "conc" : "";
    const metaText = formatNarrationMeta(entry);
    const meta = el("div", { class: "tt-chron-meta" }, [
      badge(kindLabel(kind), badgeTone),
      metaText ? el("span", { class: "tt-chron-meta-lbl", text: metaText }) : null,
    ].filter(Boolean));
    const prose = el("p", { class: "tt-chron-text", text: String(entry.text || "") });
    return el("li", { class: `tt-chron-entry k-${kind}` }, [meta, prose]);
  });
  panel.list.replaceChildren(...nodes);
  panel.list.scrollTop = panel.list.scrollHeight;
}
