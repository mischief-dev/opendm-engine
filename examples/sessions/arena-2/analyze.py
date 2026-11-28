"""Merge the 30-seed re-bench JSONLs (main 586d7f5 engine) and compute paired stats vs the heuristic.

Opus/Sonnet ran first through `anthropic:` (Messages API) and their missing seeds through `claude-code:` (CLI on
Max, PR #100). Both are the same model and prompt; they're merged under one name with a `backend` tag, and the
paired stats are also reported on the API-only subset as a sensitivity check.
"""
import collections
import glob
import json
import math
import os
import random
import statistics
import sys

R = os.path.join(os.path.dirname(os.path.abspath(__file__)), "raw")  # override: analyze.py RAW_DIR OUT.json
SCENS = ["goblin-ambush", "crypt-of-ghouls", "wyrmling-lair"]
CANON = {
    "anthropic:claude-opus-5-5": ("opus-5.5", "api"), "claude-code:claude-opus-5-5": ("opus-5.5", "cli-max"),
    "anthropic:claude-sonnet-5-5": ("sonnet-5.5", "api"), "claude-code:claude-sonnet-5-5": ("sonnet-5.5", "cli-max"),
    "typesafe:jev-1.14.0": ("jev-1.14.0", "api"), "openai:gpt-6.2-astra": ("gpt-6.2-astra", "api"),
    "gemini:gemini-4-neon": ("gemini-4-neon", "api"), "xai:grok-4.7": ("grok-4.7", "api"),
    "heuristic-tactical": ("heuristic-tactical", "offline"), "greedy": ("greedy", "offline"),
    "random": ("random", "offline"),
}
ORDER = ["opus-5.5", "sonnet-5.5", "jev-1.14.0", "gpt-6.2-astra", "gemini-4-neon", "grok-4.7", "heuristic-tactical",
         "greedy", "random"]


def tcrit(df: int) -> float:
    """Two-sided 95% t critical value (Cornish-Fisher expansion; within 0.01 of tables for df >= 4)."""
    if df <= 0:
        return float("nan")
    table = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365, 8: 2.306, 9: 2.262, 10: 2.228}
    if df in table:
        return table[df]
    z = 1.959964
    return z + (z**3 + z) / (4 * df) + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * df**2) + \
        (3 * z**7 + 19 * z**5 + 17 * z**3 - 15 * z) / (384 * df**3)


def load() -> list[dict]:
    rows, seen = [], {}
    for path in sorted(glob.glob(os.path.join(R, "*.jsonl"))):
        if os.path.basename(path) == "ledger.jsonl":
            continue
        for line in open(path):
            m = json.loads(line)
            name, backend = CANON[m["contender"]]
            key = (name, m["scenario_id"], m["seed"])
            if key in seen:
                raise SystemExit(f"duplicate match {key} in {path} and {seen[key]}")
            seen[key] = path
            rows.append({**m, "model": name, "backend": backend, "win": 1.0 if m["winner"] == "party" else 0.0})
    return rows


def paired(rows, a, b, key, scen=None, backends=None):
    by = collections.defaultdict(dict)
    for m in rows:
        if scen and m["scenario_id"] != scen:
            continue
        if backends and m["model"] == a and m["backend"] not in backends:
            continue
        by[(m["scenario_id"], m["seed"])][m["model"]] = m
    diffs = [v[a][key] - v[b][key] for v in by.values() if a in v and b in v]
    n = len(diffs)
    if n < 2:
        return {"n": n}
    mean = statistics.fmean(diffs)
    sd = statistics.stdev(diffs)
    half = tcrit(n - 1) * sd / math.sqrt(n)
    rng = random.Random(0)
    boots = sorted(statistics.fmean(rng.choices(diffs, k=n)) for _ in range(10000))
    return {"n": n, "mean": round(mean, 3), "ci_t": [round(mean - half, 3), round(mean + half, 3)],
            "ci_boot": [round(boots[249], 3), round(boots[9749], 3)],
            "a_better": sum(d > 0 for d in diffs), "b_better": sum(d < 0 for d in diffs),
            "ties": sum(d == 0 for d in diffs)}


def main() -> None:
    global R
    if len(sys.argv) > 2:
        R = sys.argv[1]
        sys.argv = [sys.argv[0], sys.argv[2]]
    rows = load()
    out = {"engine": "main 586d7f5 (claude-code: resume ran from PR #100 head 13acacd, engine-identical)",
           "enemy_agent": "heuristic-tactical", "seeds": "1-30", "scenarios": SCENS, "contenders": {},
           "paired_vs_heuristic": {}, "opus_vs_sonnet": {}}
    for c in ORDER:
        ms = [m for m in rows if m["model"] == c]
        if not ms:
            continue
        row = {"matches": len(ms), "wins": int(sum(m["win"] for m in ms)),
               "win_rate": round(statistics.fmean(m["win"] for m in ms), 3),
               "composite": round(statistics.fmean(m["composite_score"] for m in ms), 2),
               "legality": round(statistics.fmean(m["rules_legality_score"] for m in ms), 2),
               "violations": sum(m["violations"] for m in ms),
               "violations_per_match": round(statistics.fmean(m["violations"] for m in ms), 2),
               "backends": dict(collections.Counter(m["backend"] for m in ms)), "by_scenario": {}}
        for s in SCENS:
            ss = [m for m in ms if m["scenario_id"] == s]
            if ss:
                row["by_scenario"][s] = {"matches": len(ss), "wins": int(sum(m["win"] for m in ss)),
                                         "win_rate": round(statistics.fmean(m["win"] for m in ss), 3),
                                         "composite": round(statistics.fmean(m["composite_score"] for m in ss), 2),
                                         "violations": sum(m["violations"] for m in ss)}
        out["contenders"][c] = row
    for c in ORDER:
        if c == "heuristic-tactical" or c not in out["contenders"]:
            continue
        p = {"composite_all": paired(rows, c, "heuristic-tactical", "composite_score"),
             "win_all": paired(rows, c, "heuristic-tactical", "win"),
             "composite_by_scenario": {s: paired(rows, c, "heuristic-tactical", "composite_score", s) for s in SCENS},
             "win_by_scenario": {s: paired(rows, c, "heuristic-tactical", "win", s) for s in SCENS}}
        if c in ("opus-5.5", "sonnet-5.5"):
            p["composite_all_api_only"] = paired(rows, c, "heuristic-tactical", "composite_score", backends={"api"})
            p["win_all_api_only"] = paired(rows, c, "heuristic-tactical", "win", backends={"api"})
        out["paired_vs_heuristic"][c] = p
    out["opus_vs_sonnet"] = {"composite_all": paired(rows, "opus-5.5", "sonnet-5.5", "composite_score"),
                             "win_all": paired(rows, "opus-5.5", "sonnet-5.5", "win"),
                             "composite_by_scenario": {s: paired(rows, "opus-5.5", "sonnet-5.5", "composite_score", s)
                                                       for s in SCENS}}
    spend = collections.Counter()
    for line in open(os.path.join(R, "ledger.jsonl")):
        r = json.loads(line)
        if r.get("type") == "settle":
            spend[r["contender"]] += float(r["metered_usd"] or 0) if r.get("metered_usd") is not None else 0.0
    out["metered_spend_usd"] = {k: round(v, 2) for k, v in spend.items()}
    out["metered_spend_total_usd"] = round(sum(spend.values()), 2)
    out["matches"] = [{k: m[k] for k in ("model", "backend", "contender", "scenario_id", "seed", "winner", "rounds",
                                         "composite_score", "rules_legality_score", "tactical_score",
                                         "coordination_score", "outcome_score", "violations", "wasted_immune_hits",
                                         "digest")} for m in rows]
    json.dump(out, open(sys.argv[1] if len(sys.argv) > 1 else "combined.json", "w"), indent=1)
    slim = {k: v for k, v in out.items() if k != "matches"}
    print(json.dumps(slim, indent=1))


if __name__ == "__main__":
    main()
