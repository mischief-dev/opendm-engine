/**
 * SVG fog-of-war map for the AI DM table (#224). Draws the grid from the
 * map model (dm-model.js), tokens only where the payload put them, and object
 * markers for known objects. Dragging your own token previews a path over
 * known tiles; dropping it asks the caller to commit the move. The reveal
 * itself only ever comes from the server's delta.
 *
 * Every text goes through textContent; no HTML strings, no inline styles.
 */

import { TILE_FT, gridCells, objectsAt, parseTileId, previewPath, tileClasses, tileId, tileState, tileTitle, tokenLetter } from "./dm-model.js";

const PX = 8; // SVG units per foot: one 5-ft tile is 40 units
const CELL = TILE_FT * PX;
const NS = "http://www.w3.org/2000/svg";

function svg(tag, attrs = {}, text) {
  const node = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v != null) node.setAttribute(k, String(v));
  if (text != null) node.textContent = String(text);
  return node;
}

/**
 * @param {HTMLElement} host
 * @param {{ onMove: (to: {x:number,y:number}) => void, onObject: (obj: object) => void, onNote: (text: string) => void }} handlers
 */
export function createMap(host, handlers) {
  const root = svg("svg", { class: "dm-map", role: "img", "aria-label": "Fog of war map" });
  const tilesLayer = svg("g", { class: "layer-tiles" });
  const pathLayer = svg("g", { class: "layer-path" });
  const objLayer = svg("g", { class: "layer-objects" });
  const tokLayer = svg("g", { class: "layer-tokens" });
  root.append(tilesLayer, pathLayer, objLayer, tokLayer);
  host.replaceChildren(root);

  let model = null;
  let opts = { selfId: null, canMove: false, maxFt: 30, colors: {} };
  let drag = null;

  function toFeet(evt) {
    const ctm = root.getScreenCTM();
    if (!ctm) return null;
    const pt = new DOMPoint(evt.clientX, evt.clientY).matrixTransform(ctm.inverse());
    return { x: Math.floor(pt.x / CELL) * TILE_FT, y: Math.floor(pt.y / CELL) * TILE_FT };
  }

  function showPath(result) {
    pathLayer.replaceChildren();
    if (!result) return;
    for (const id of result.path) {
      const p = parseTileId(id);
      pathLayer.append(svg("rect", { x: p.x * PX + 6, y: p.y * PX + 6, width: CELL - 12, height: CELL - 12, rx: 4, class: result.ok ? "path-ok" : "path-bad" }));
    }
  }

  function paint() {
    if (!model) return;
    const b = model.bounds;
    const w = (b.max_x - b.min_x + TILE_FT) * PX;
    const h = (b.max_y - b.min_y + TILE_FT) * PX;
    root.setAttribute("viewBox", `${b.min_x * PX} ${b.min_y * PX} ${w} ${h}`);
    const tiles = [];
    for (const c of gridCells(b)) {
      const r = svg("rect", { x: c.x * PX, y: c.y * PX, width: CELL, height: CELL, class: tileClasses(model, c.id), "data-tile": c.id });
      r.append(svg("title", {}, tileTitle(model, c.id)));
      tiles.push(r);
    }
    tilesLayer.replaceChildren(...tiles);
    const objs = [];
    for (const o of Object.values(model.objects)) {
      const st = tileState(model, tileId(o.pos));
      if (st === "hidden") continue;
      const g = svg("g", { class: `obj obj-${o.kind} ${st === "visible" ? "obj-live" : "obj-dim"}`, "data-object": o.id, tabindex: st === "visible" ? 0 : null, role: "button" });
      g.append(svg("rect", { x: o.pos.x * PX + 10, y: o.pos.y * PX + 10, width: CELL - 20, height: CELL - 20, rx: 3 }));
      g.append(svg("title", {}, `${o.name} (${o.state})${st === "visible" ? "" : " - last seen"}`));
      objs.push(g);
    }
    objLayer.replaceChildren(...objs);
    const toks = [];
    for (const t of Object.values(model.tokens)) {
      const cls = t.side === "party" ? `tok tok-${opts.colors[t.id] ?? 0}` : `tok tok-${t.side}`;
      const band = t.side !== "party" && t.hp_band ? ` band-${t.hp_band}` : "";
      const g = svg("g", { class: `${cls}${band}${t.id === opts.selfId ? " tok-self" : ""}`, "data-token": t.id });
      const cx = t.pos.x * PX + CELL / 2;
      const cy = t.pos.y * PX + CELL / 2;
      g.append(svg("circle", { cx, cy, r: CELL * 0.34 }));
      g.append(svg("text", { x: cx, y: cy + 5, "text-anchor": "middle" }, tokenLetter(t.name, t.id)));
      const hp = t.side === "party" && t.hp != null ? ` ${t.hp}/${t.hp_max} HP` : t.hp_band ? ` (${t.hp_band})` : "";
      g.append(svg("title", {}, `${t.name || t.id}${hp}`));
      toks.push(g);
    }
    tokLayer.replaceChildren(...toks);
  }

  root.addEventListener("pointerdown", (evt) => {
    const tokEl = evt.target.closest && evt.target.closest("[data-token]");
    if (tokEl && opts.canMove && tokEl.getAttribute("data-token") === opts.selfId && model.tokens[opts.selfId]) {
      drag = { from: model.tokens[opts.selfId].pos, last: null };
      root.setPointerCapture(evt.pointerId);
      evt.preventDefault();
      return;
    }
    const objEl = evt.target.closest && evt.target.closest("[data-object]");
    if (objEl) {
      const o = model.objects[objEl.getAttribute("data-object")];
      if (o && tileState(model, tileId(o.pos)) === "visible") handlers.onObject(o);
      else if (o) handlers.onNote(`${o.name}: last seen ${o.state}. Get it in view to act on it.`);
      return;
    }
    const tileEl = evt.target.closest && evt.target.closest("[data-tile]");
    if (tileEl) {
      const id = tileEl.getAttribute("data-tile");
      const here = objectsAt(model, id).filter((o) => tileState(model, id) === "visible");
      if (here.length) handlers.onObject(here[0]);
      else handlers.onNote(tileTitle(model, id));
    }
  });

  root.addEventListener("pointermove", (evt) => {
    if (!drag) return;
    const to = toFeet(evt);
    if (!to || (drag.last && drag.last.x === to.x && drag.last.y === to.y)) return;
    drag.last = to;
    const res = previewPath(model, drag.from, to, opts.maxFt);
    showPath(res.ok ? res : { ok: false, path: tileState(model, tileId(to)) === "hidden" ? [] : [tileId(to)] });
    handlers.onNote(res.ok ? `Move to (${to.x},${to.y}): ${res.cost} ft over known tiles.` : `Can't preview (${to.x},${to.y}): ${res.reason}.`);
  });

  function endDrag(evt, commit) {
    if (!drag) return;
    const to = drag.last;
    const from = drag.from;
    drag = null;
    try {
      root.releasePointerCapture(evt.pointerId);
    } catch {
      /* already released */
    }
    showPath(null);
    if (!commit || !to) return;
    const res = previewPath(model, from, to, opts.maxFt);
    if (res.ok) handlers.onMove(to);
    else handlers.onNote(`Not moved: ${res.reason}.`);
  }
  root.addEventListener("pointerup", (evt) => endDrag(evt, true));
  root.addEventListener("pointercancel", (evt) => endDrag(evt, false));

  return {
    /** @param {object} m map model  @param {object} o render options */
    render(m, o = {}) {
      model = m;
      opts = { ...opts, ...o };
      paint();
    },
  };
}

/** Legend items for the swatches: [class, label]. */
export const LEGEND = [
  ["t-hidden", "Hidden"],
  ["t-remembered", "Remembered"],
  ["t-visible", "Visible"],
  ["t-visible t-wall", "Wall"],
  ["t-visible t-door", "Door"],
];
