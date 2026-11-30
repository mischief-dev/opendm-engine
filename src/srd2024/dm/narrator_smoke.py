"""Live smoke run for `--narrator llm` (#253). Not a unit test: it makes real, paid model calls.

Plays the fixture with the director on a 127.0.0.1 server (one human seat played by this script,
two AI seats), and walks the human seat into every room. It prints each line's source, the
generated scene and ending lines, latency, fallback and judge counts by reason code, tokens and estimated
USD. It never prints a key, a prompt, a response body, or any other model text.

`--probe` instead makes one tiny call per entry of `THINKING_CANDIDATES` and reports which
thinking settings the live API accepts.
"""

from __future__ import annotations

import argparse
import http.client
import json
import sys
import threading
from typing import Any

from srd2024.arena.agents import HttpTransport

from . import ai_players
from .llm_narrator import KEY_ENV, LiveNarrator, NarratorConfigError, THINKING_CANDIDATES, THINKING_CONFIG, check_config, check_key
from .module import load_fixture

ME = "bram"
SEATS = [{"seat_id": s, "prefab_id": s, "seat": "human" if s == ME else "ai"} for s in (ME, "talia", "aldric")]
MAX_REQUESTS = 400


class _Table:
    """The one human seat, over HTTP."""

    def __init__(self, server: Any) -> None:
        self.port, self.token = server.port, server.token

    def call(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=120)
        headers = {"Authorization": f"Bearer {self.token}", "Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        try:
            conn.request(method, path, json.dumps(body) if body is not None else None, headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()

    def view(self) -> dict[str, Any]:
        status, body = self.call("GET", f"/api/dm/view?viewer={ME}")
        if status != 200:
            raise RuntimeError(f"the table answered HTTP {status}")
        return body

    def act(self, intent: dict[str, Any]) -> bool:
        return self.call("POST", "/api/dm/intent", {"viewer": ME, "intent": intent})[0] == 200


def _toward_new_room(view: dict[str, Any], entered: set[str]) -> list[dict[str, Any]]:
    _, open_, _ = ai_players._known_grid(view)
    me = next((t for t in view["map"]["tokens"] if t["id"] == ME), None)
    if me is None:
        return []
    blocked = {ai_players._xy(t["pos"]) for t in view["map"]["tokens"] if t["id"] != ME}
    goals = {ai_players._xy(t["pos"]) for t in view["map"]["tiles"] if t["room_id"] and t["room_id"] not in entered and not t["blocks_move"]} - blocked
    path = ai_players._path(ai_players._xy(me["pos"]), goals, open_, blocked)
    move = ai_players._move_along(ME, path) if path else None
    return [move] if move else []


def _turn(table: _Table, body: dict[str, Any], entered: set[str], rooms: int) -> None:
    view = body["view"]
    wait = {"type": "wait", "actor_id": ME}
    if view["mode"] == "combat":
        weapon = (body["controls"].get("weapons") or [{}])[0].get("slug")
        foes = [t["id"] for t in view["map"]["tokens"] if t["side"] == "enemy" and t["hp_band"] != "down"]
        if not any(table.act({"type": "attack", "actor_id": ME, "target_id": f, "weapon": weapon}) for f in foes):
            table.act({"type": "end_turn", "actor_id": ME})
        return
    options = ai_players.candidate_exploration_intents(view, ME)
    if len(entered) < rooms:  # see every room before making the choice that ends the game
        options = [*_toward_new_room(view, entered), *(i for i in options if i["type"] != "choose")]
    for intent in [*options, wait]:
        if table.act(intent):
            return


def play(live: LiveNarrator, module: dict[str, Any], rules: Any, seed: int) -> dict[str, Any]:
    from .web import DMGame, DMServer, ExplorationEngine

    game = DMGame(module, engine_factory=lambda: ExplorationEngine(rules), seed=seed, dm_stub=False, narrator="llm", live=live)
    server = DMServer(game)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        table = _Table(server)
        status, _ = table.call("POST", "/api/dm/start", {"seats": SEATS})
        if status != 200:
            raise RuntimeError(f"start answered HTTP {status}")
        entered: set[str] = set()
        body = table.view()
        for _ in range(MAX_REQUESTS):
            live.wait_idle(6 * live.timeout_s)  # only the smoke run waits, so no job overflows
            body = table.view()
            if body["view"]["room_id"]:
                entered.add(body["view"]["room_id"])
            director = body["director"]
            if director["outcome"] or body["view"]["mode"] == "ended":
                break
            if director["decision"]:
                table.call("POST", "/api/dm/decision", {"viewer": ME, "decision_id": director["decision"]["id"], "option": "continue"})
            elif body["view"]["active_actor_id"] != ME:
                raise RuntimeError("the game is waiting for a seat that isn't human")
            else:
                _turn(table, body, entered, len(module["rooms"]))
        return {"lines": body["narration"], "entries": dict(game._chronicles[ME].entries), "entered": entered, "outcome": (body["director"]["outcome"] or {}).get("outcome")}
    finally:
        server.shutdown()
        server.server_close()


def _pct(values: list[int], q: float) -> int:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))] if ordered else 0


def report(live: LiveNarrator, run: dict[str, Any], module: dict[str, Any], seed: int) -> set[str]:
    """Print one game's results. Returns the rooms whose scene line was generated."""
    scenes = {rid: room for room, rid in run["entries"].items()}
    generated = {scenes[w["line"]["request_id"]] for w in run["lines"] if w["line"]["source"] == "llm" and w["line"]["request_id"] in scenes}
    print(f"== game seed={seed} outcome={run['outcome']} scene_context={live.scene_context} thinking={json.dumps(live.driver.thinking)} (UNVERIFIED until --probe)")
    for w in run["lines"]:
        line = w["line"]
        room = scenes.get(line["request_id"])
        what = f"scene={room}" if room else "ending" if w["beat"] == "resolution" else ""
        text = f" {what}: {line['text'] if line['source'] == 'llm' else '(template kept)'}" if what else ""
        print(f"line {line['request_id']} beat={w['beat']} source={line['source']} rev={line['rev']}{text}")
    print(f"scenes: generated={len(generated)} template={len(scenes) - len(generated)} not_entered={sorted({r['id'] for r in module['rooms']} - set(scenes.values()))}")
    print(f"latency_ms: p50={_pct(live.latency_ms, 0.5)} p95={_pct(live.latency_ms, 0.95)} calls={len(live.latency_ms)}")
    for key in ("calls", "lines", "fallback_lines", "judge", "tokens"):
        print(f"{key}: {json.dumps(dict(sorted(live.stats[key].items())))}")
    print(f"estimated_usd: {live.spend.spent_usd:.4f} of {live.spend.limit_usd:.2f} (worst case where usage was missing)")
    print(f"offline_reason: {live.offline_reason or 'none'}", flush=True)
    return generated


def probe(module: dict[str, Any], config: dict[str, Any], transport: HttpTransport | None) -> int:
    """Ask the live API which thinking settings it accepts. Exit 0 only if the configured one works."""
    works = False
    spend = None
    for candidate in THINKING_CANDIDATES:
        live = LiveNarrator(module, http_transport=transport, **config)
        spend = live.spend = spend or live.spend  # one cap for the whole probe
        live.driver.thinking = dict(candidate)
        text, reason = live._call(ME, "probe", 'Reply with only the JSON object {"text": "ok"}.', {}, temperature=0.0)
        configured = candidate == THINKING_CONFIG
        works = works or (configured and not reason)
        tokens = dict(live.stats["tokens"])
        print(f"probe thinkingConfig={json.dumps(candidate)} result={reason or 'accepted'} thinking_tokens={tokens.get('thinking', 0)} ms={_pct(live.latency_ms, 0.5)}{' (configured)' if configured else ''}")
        live.close()
    print(f"estimated_usd: {spend.spent_usd if spend else 0:.4f}", flush=True)
    return 0 if works else 1


def main(argv: list[str] | None = None, *, http_transport: HttpTransport | None = None) -> int:
    words = [str(a) for a in (sys.argv[1:] if argv is None else argv)]
    if any("key" in w.lower() for w in words if w.startswith("-")):
        print(f"Error: there is no API key option. Set ${KEY_ENV} in the environment.", file=sys.stderr)
        return 2
    p = argparse.ArgumentParser(prog="srd-dm-narrator-smoke", description="Live smoke run for the AI DM model narrator. Makes real, paid model calls.")
    p.add_argument("--probe", action="store_true", help="Only check which thinking settings the live API accepts.")
    p.add_argument("--seeds", type=int, nargs="+", default=[42, 1, 2], help="Games to try, until every room has been entered.")
    p.add_argument("--scene-context", default=None)
    p.add_argument("--narrator-timeout-s", type=float, default=None)
    p.add_argument("--narrator-budget-usd", type=float, default=None, help="Cap for each game (or for the whole probe).")
    p.add_argument("--rules", default=None)
    args = p.parse_args(argv)
    try:
        config = check_config(timeout_s=args.narrator_timeout_s, budget_usd=args.narrator_budget_usd, scene_context=args.scene_context)
        check_key()
    except NarratorConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    from srd2024.runtime.rules_bridge import load_rules_store

    module = load_fixture()
    if args.probe:
        return probe(module, config, http_transport)
    rules = load_rules_store(args.rules)
    rooms = {r["id"] for r in module["rooms"]}
    entered: set[str] = set()
    generated: set[str] = set()
    for seed in args.seeds:
        live = LiveNarrator(module, http_transport=http_transport, **config)
        run = play(live, module, rules, seed)
        generated |= report(live, run, module, seed)
        entered |= run["entered"]
        if entered >= rooms:
            break
    print(f"== all games: rooms entered={sorted(entered)} missing={sorted(rooms - entered)} scene text generated for={sorted(generated)}")
    return 0 if entered >= rooms and generated else 1


if __name__ == "__main__":
    raise SystemExit(main())
