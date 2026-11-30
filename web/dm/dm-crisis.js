/**
 * Crisis panel for the AI DM table (#237, mockup tab 5). It renders the player-safe
 * `director` object, and stays hidden without one (DM stub). Server text is untrusted and
 * only set with textContent. Epilogue prose belongs to the Chronicle; free-text answers
 * are connected once the intent mapper lands.
 */

const OUTCOME = { resolved: "The story is finished.", retreated: "The party retreated. The story is unfinished.", gave_up: "The party gave up. The story is unfinished.", wiped: "The party fell. The story is unfinished." };
const OPTION = { continue: "Continue", retreat: "Retreat", give_up: "Give up and end the run" };

/** True while the server refuses ordinary intents: a decision is open or the run is over. */
export function playPaused(director) {
  return Boolean(director && (director.decision || director.outcome));
}

/** `{ lines, buttons: [{ label, enabled, option?, intent? }], decisionId }`, or null. */
export function crisisModel(director, nameOf = (id) => id) {
  if (!director) return null;
  const { decision: d, retreat: r, outcome: o } = director;
  const lines = [`Party status: ${String(director.party_status).replace(/_/g, " ")}`];
  if (o) {
    lines.push(Object.hasOwn(OUTCOME, o.outcome) ? OUTCOME[o.outcome] : "The run is over.");
    return { lines, buttons: [], decisionId: null };
  }
  const buttons = [];
  if (r) {
    lines.push(r.can_leave_now ? "The party is retreating." : "The party will retreat when this fight ends. Leaving during a fight isn't supported yet.");
    if (r.next_intent) buttons.push({ label: "Move toward the exit", enabled: true, intent: r.next_intent });
  }
  if (d) {
    for (const t of d.triggers) lines.push(t.kind === "ally_dead" ? `${nameOf(t.actor_id)} has died.` : "The party is close to falling.");
    lines.push(`Waiting for: ${d.waiting_on.map(nameOf).join(", ")}`);
  }
  for (const id of d ? d.options : ["give_up"]) {
    if (Object.hasOwn(OPTION, id)) buttons.push({ label: OPTION[id], enabled: id === "give_up" || d.can_answer, option: id });
  }
  return { lines, buttons, decisionId: d ? d.id : null };
}

/** `onDecide(decisionId | null, option)` and `onIntent(intent)` send to the server. */
export function createCrisisPanel(host, { onDecide, onIntent }) {
  return function render(director, nameOf) {
    const m = crisisModel(director, nameOf);
    host.hidden = !m;
    host.replaceChildren();
    if (!m) return;
    const row = document.createElement("div");
    row.className = "dm-row";
    for (const line of m.lines) {
      const p = document.createElement("p");
      p.textContent = line;
      host.append(p);
    }
    for (const b of m.buttons) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn";
      btn.textContent = b.label;
      btn.disabled = !b.enabled;
      btn.addEventListener("click", () => {
        if (b.intent) onIntent(b.intent);
        else if (b.option !== "give_up" || window.confirm("End the run for everyone?")) onDecide(m.decisionId, b.option);
      });
      row.append(btn);
    }
    host.append(row);
  };
}
