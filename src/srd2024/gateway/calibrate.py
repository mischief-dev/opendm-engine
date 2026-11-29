"""`srd-gateway calibrate`: measure what a real LLM-seat run costs, through the gateway's own accounting (#191).

Each calibration run goes through exactly the path a tester's run takes: a run pass from the broker, every model
call through the broker's chat endpoint (pinned model, clamp, reserve-then-settle against the per-run, per-tester and
global caps) and the broker's usage-based settlement. Only the driver is local: an `openai-compat` LLM seat pointed at
the broker's URL with the run bearer, playing the party in a built-in scenario against the heuristic enemy.

Each run uses a throwaway operator tester (no invite), revoked when the run ends, so calibration never takes a
tester slot and owes no feedback. The report has tokens and USD per run as the gateway recorded them, to check
against the provider's billing before `pricing` and `caps.per_run_usd` are set.

It spends real budget (it counts toward the global daily cap). It isn't run in tests; tests use the fake provider.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from typing import Any

from srd2024.arena.agents import HeuristicTacticalDriver, create_driver
from srd2024.arena.runner import run_match
from srd2024.engine.store import RulesStore

from .store import sha256_hex

DEFAULT_SCENARIO = "goblin-ambush"


def calibrate(gw: Any, *, runs: int = 3, scenario: str = DEFAULT_SCENARIO, seed: int = 1,
              rules: RulesStore | None = None, max_tokens: int | None = None,
              driver_factory: Callable[..., Any] = create_driver) -> dict[str, Any]:
    """Run `runs` LLM-seat matches through `gw`'s broker (the gateway must be started) and report the accounting."""
    if not 1 <= runs <= 10:
        raise ValueError("runs must be 1..10")
    rules = rules or (RulesStore(gw.config.rules_path) if gw.config.rules_path else RulesStore())
    cfg = gw.config
    store, broker = gw.store, gw.broker
    keys: dict[str, str] = {}
    original_lookup = broker.tester_for_child_key

    def lookup(child_key: str) -> str | None:
        h = sha256_hex(child_key)
        return keys.get(h) or original_lookup(child_key)

    broker.tester_for_child_key = lookup
    out_runs: list[dict[str, Any]] = []
    try:
        for i in range(runs):
            entry: dict[str, Any] = {"index": i, "scenario": scenario, "seed": seed + i}
            tester_id: str | None = None
            try:
                # Created inside the try, so the finally revokes it whatever fails after this line (#195 MF3).
                handle = f"calibrate-{int(time.time())}-{i}-{secrets.token_hex(2)}"
                tester_id = store.create_tester(handle, start_tokens=1, token_ttl_days=1)
                child_key = secrets.token_urlsafe(32)
                keys[sha256_hex(child_key)] = tester_id
                gw.audit.write("calibrate_start", tester=tester_id, scenario=scenario, seed=seed + i)
                status, issued = broker.issue_run(child_key, {"kind": "encounter"})
                if status != 200:
                    entry.update(error=f"run refused: {status} {issued.get('reason') or issued.get('error')}")
                    out_runs.append(entry)
                    break
                run_id = issued["run_id"]
                driver = driver_factory(
                    f"openai-compat:{issued['model']}", rules=rules, seed=seed + i, api_base=issued["base_url"],
                    api_key=issued["run_bearer"], max_tokens=max_tokens or cfg.provider.max_tokens,
                    timeout_s=cfg.provider.timeout_s + 5,
                )
                started = time.monotonic()
                match_error = None
                try:
                    t = run_match(scenario, party_driver=driver, enemy_driver=HeuristicTacticalDriver(rules),
                                  rules=rules, seed=seed + i)
                    entry.update(winner=t.get("winner"), rounds=t.get("rounds"))
                except Exception as exc:  # a provider outage or cap mid-run ends the match; still report spend
                    match_error = type(exc).__name__
                entry["seconds"] = round(time.monotonic() - started, 1)
                broker.end_run(child_key, run_id, {"outcome": "aborted", "reason": "error"} if match_error
                               else {"outcome": "finished"})
                r = store.run(run_id)
                calls = store.q("SELECT status, prompt_tokens, completion_tokens, cached_tokens, cost_usd FROM calls "
                                "WHERE run_id=?", (run_id,))
                entry.update(
                    run_id=run_id,
                    calls=len(calls),
                    failed_calls=sum(1 for c in calls if not 200 <= int(c["status"]) < 300),
                    prompt_tokens=sum(int(c["prompt_tokens"]) for c in calls),
                    output_tokens=sum(int(c["completion_tokens"]) for c in calls),
                    cached_tokens=sum(int(c["cached_tokens"]) for c in calls),
                    cost_usd=round(float(r["cost_usd"]), 6),
                    hit_cap=bool(r["capped"]),
                )
                if match_error:
                    entry["error"] = match_error
                out_runs.append(entry)
            finally:
                if tester_id is not None:
                    store.revoke_tester(tester_id)
                    try:
                        gw.audit.write("calibrate_end", tester=tester_id)
                    except OSError:
                        pass  # the revoke already happened; a failing audit disk mustn't hide the original error
    finally:
        broker.tester_for_child_key = original_lookup

    done = [r for r in out_runs if "run_id" in r]
    costs = [r["cost_usd"] for r in done]
    p = cfg.provider
    return {
        "model": p.model,
        "provider_api": p.api + (" (streamGenerateContent)" if p.api == "gemini" and p.gemini_stream else ""),
        "thinking_level": p.thinking_level,
        "max_tokens": max_tokens or p.max_tokens,
        "pricing_per_mtok": {"input": p.pricing.input_per_mtok, "output": p.pricing.output_per_mtok,
                             "cached_input": p.pricing.cached_input_per_mtok},
        "caps": {"per_run_usd": cfg.caps.per_run_usd, "per_tester_day_usd": cfg.caps.per_tester_day_usd,
                 "global_day_usd": cfg.caps.global_day_usd},
        "runs": out_runs,
        "summary": {
            "completed_runs": len(done),
            "total_cost_usd": round(sum(costs), 6),
            "mean_cost_usd": round(sum(costs) / len(costs), 6) if costs else None,
            "max_cost_usd": max(costs) if costs else None,
            "runs_that_hit_the_per_run_cap": sum(1 for r in done if r["hit_cap"]),
            "global_spent_today_usd": round(store.spent_today(), 6),
        },
        "check": "Compare total_cost_usd and the token counts with the provider's billing for the same window "
                 "before changing pricing or caps.per_run_usd.",
    }
