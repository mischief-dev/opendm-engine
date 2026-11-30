/**
 * Picks up model narration for the AI DM table (#253, `--narrator llm`).
 *
 * The server shows template lines first and may replace their text later. While
 * a seat's view has a numeric `narration_rev`, this asks for that view again
 * every POLL_MS and passes on only its narration. It never renders the table,
 * so typed text, proposals and the selection are left alone.
 *
 * One request at a time: the next is scheduled only after the last has ended.
 * A reply for a seat that's no longer shown, or that a newer load replaced, is
 * dropped. There is no DOM here, so web/tests can run it under node.
 */

export const POLL_MS = 2000;

/** True only for a server whose narrator is llm. */
export function isLive(rev) {
  return Number.isInteger(rev) && rev >= 0;
}

/**
 * `fetchView(viewer)` resolves to a view body or null. `apply(viewer, narration)`
 * gets the seat's narration. `getEventId()` is the last event this client has:
 * lines ahead of it are held back, so they are passed on again once it moves.
 */
export function createPoll({ fetchView, apply, getEventId, schedule = setTimeout, cancel = clearTimeout }) {
  let run = 0;
  let timer = null;
  let viewer = null;
  let last = null;

  function later(mine) {
    timer = schedule(() => tick(mine), POLL_MS);
  }

  async function tick(mine) {
    timer = null;
    const seat = viewer;
    let body = null;
    try {
      body = await fetchView(seat);
    } catch {
      body = null;
    }
    if (mine !== run) return; // stopped, or watching something else, while it was on its way
    if (body && !isLive(body.narration_rev)) return stop();
    if (body) {
      const key = `${body.narration_rev}:${getEventId()}`;
      if (key !== last) {
        last = key;
        apply(seat, Array.isArray(body.narration) ? body.narration : []);
      }
    }
    later(mine);
  }

  function stop() {
    run += 1;
    if (timer !== null) cancel(timer);
    timer = null;
    viewer = null;
  }

  return {
    stop,
    /** Call after each full view load. Anything but a live seat stops the polling. */
    watch(seat, rev) {
      stop();
      if (!seat || !isLive(rev)) return;
      viewer = seat;
      last = `${rev}:${getEventId()}`;
      later(run);
    },
  };
}
