"""Replay every committed trace, and pin how each legacy-engine trace fails (#199).

Every `*.trace.json` that git tracks falls in exactly one bucket:

- **Replays.** Arena traces (`replay_match`) and dungeon traces
  (`replay_dungeon`) must replay to the recorded digest.
- **Legacy.** Traces in `examples/sessions/legacy-engine/` were recorded on an
  older engine, and a later rules fix rejects one of their recorded intents.
  They can't be regenerated, because their intents came from an LLM or a
  human, and replaying them on the old rules would hide the fix. They are
  kept as records of the games that found the bugs. Each one has an entry in
  `legacy-engine/manifest.json` with a reason, the trace's SHA-256, and the
  `seq` of the first action whose recorded intent or events the current
  engine no longer reproduces.

The check fails when:

- a trace outside `legacy-engine/` doesn't replay;
- a legacy trace is missing from the manifest, or a manifest entry has no file;
- a legacy trace's bytes change (SHA-256);
- a legacy trace replays again (promote it out of `legacy-engine/`);
- a legacy trace's first divergence moves, which means an engine change
  touched what that game exercises. Read the change, update the entry's
  reason if needed, and run `--update` to re-pin.

Usage:
  PYTHONPATH=src python3 scripts/check_trace_replay.py           # check, exit 1 on drift
  PYTHONPATH=src python3 scripts/check_trace_replay.py --update  # re-pin sha256 and first_divergent_seq
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

LEGACY_DIR = "examples/sessions/legacy-engine"
MANIFEST = f"{LEGACY_DIR}/manifest.json"
MANIFEST_SCHEMA = 1


class TraceCheckError(Exception):
    """The repository state can't be checked (git missing, bad manifest)."""


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def tracked_traces(repo: Path) -> list[str]:
    """Repo-relative paths of every committed `*.trace.json`, sorted."""
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "ls-files", "-z", "--", ":(glob)**/*.trace.json"],
            check=True,
            capture_output=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise TraceCheckError(f"git ls-files failed in {repo}: {exc}") from exc
    return sorted(p for p in out.decode("utf-8").split("\0") if p)


def is_legacy(rel: str) -> bool:
    return rel.startswith(LEGACY_DIR + "/") and rel.count("/") == LEGACY_DIR.count("/") + 1


def load_manifest(repo: Path) -> dict[str, Any]:
    path = repo / MANIFEST
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TraceCheckError(f"{MANIFEST}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != MANIFEST_SCHEMA or not isinstance(data.get("traces"), dict):
        raise TraceCheckError(f"{MANIFEST}: expected {{\"schema\": {MANIFEST_SCHEMA}, \"traces\": {{...}}}}")
    for name, entry in data["traces"].items():
        if not isinstance(entry, dict):
            raise TraceCheckError(f"{MANIFEST}: {name}: entry is not an object")
        if not isinstance(entry.get("reason"), str) or not entry["reason"].strip():
            raise TraceCheckError(f"{MANIFEST}: {name}: needs a non-empty reason")
        issues = entry.get("issues")
        if not isinstance(issues, list) or not issues or not all(isinstance(i, int) and not isinstance(i, bool) for i in issues):
            raise TraceCheckError(f"{MANIFEST}: {name}: issues must be a non-empty list of issue numbers")
    return data


def first_divergence(original: list[Any], replayed: list[Any]) -> int | None:
    """`seq` of the first recorded action the replay doesn't reproduce, or None if every action matches.

    An action matches when its actor, intent and events are equal. If one list
    is a prefix of the other, the divergence is the first action past the end
    of the shorter one (its `seq`, or its index when it has none).
    """
    for i, (a, b) in enumerate(zip(original, replayed)):
        if not isinstance(a, dict) or not isinstance(b, dict):
            return i
        if (a.get("actor_id"), a.get("intent"), a.get("events")) != (b.get("actor_id"), b.get("intent"), b.get("events")):
            seq = a.get("seq")
            return seq if isinstance(seq, int) and not isinstance(seq, bool) else i
    if len(original) == len(replayed):
        return None
    longer = original if len(original) > len(replayed) else replayed
    extra = longer[min(len(original), len(replayed))]
    seq = extra.get("seq") if isinstance(extra, dict) else None
    return seq if isinstance(seq, int) and not isinstance(seq, bool) else min(len(original), len(replayed))


def replay_one(trace: dict[str, Any], rules: Any) -> dict[str, Any]:
    """Replay a trace of either kind. Returns `{ok, error, first_divergent_seq, first_rejection}`."""
    if trace.get("kind") == "dungeon_trace":
        from srd2024.arena.dungeon import replay_dungeon

        rep = replay_dungeon(trace, rules)
        ok = bool(rep.get("deterministic_match"))
        return {
            "ok": ok,
            "error": rep.get("error") or ("" if ok else "; ".join(str(d) for d in (rep.get("diffs") or [])[:3])),
            "first_divergent_seq": None,
            "first_rejection": "",
        }

    from srd2024.arena.runner import replay_match

    rep = replay_match(trace, rules)
    ok = bool(rep.get("deterministic_match"))
    replayed = rep.get("replayed_transcript") or {}
    seq = first_divergence(list(trace.get("actions") or []), list(replayed.get("actions") or [])) if replayed else None
    rejection = ""
    recorded = {json.dumps(v.get("intent"), sort_keys=True) for v in (trace.get("violations") or []) if isinstance(v, dict)}
    for v in replayed.get("violations") or []:
        if isinstance(v, dict) and json.dumps(v.get("intent"), sort_keys=True) not in recorded:
            rejection = str(v.get("error") or "")
            break
    return {
        "ok": ok,
        "error": rep.get("error") or ("" if ok else "; ".join(str(d) for d in (rep.get("diffs") or [])[:3])),
        "first_divergent_seq": seq,
        "first_rejection": rejection,
        "replay_status": rep.get("replay_status"),
    }


def check(repo: Path, *, update: bool = False, out=sys.stdout) -> list[str]:
    """Return a list of problems (empty when everything is as pinned). With `update`, re-pin the manifest."""
    from srd2024.engine.store import RulesStore

    rules = RulesStore()
    manifest = load_manifest(repo)
    entries: dict[str, Any] = manifest["traces"]
    problems: list[str] = []
    traces = tracked_traces(repo)
    if not traces:
        problems.append("no committed traces found")
    legacy_seen: set[str] = set()
    changed = False

    for rel in traces:
        raw = (repo / rel).read_bytes()
        try:
            trace = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            problems.append(f"{rel}: not valid UTF-8 JSON: {exc}")
            continue
        res = replay_one(trace, rules)

        if not is_legacy(rel):
            if res["ok"]:
                print(f"ok      {rel}", file=out)
            else:
                problems.append(
                    f"{rel}: does not replay ({res['error']}). Fix the regression, or, if a rules fix made the "
                    f"recorded game illegal, move it to {LEGACY_DIR}/ with a manifest entry."
                )
            continue

        name = rel.rsplit("/", 1)[1]
        legacy_seen.add(name)
        entry = entries.get(name)
        if entry is None:
            problems.append(f"{rel}: legacy trace has no entry in {MANIFEST} (add a reason and issues, then --update)")
            continue
        sha = hashlib.sha256(raw).hexdigest()
        if res["ok"]:
            problems.append(f"{rel}: replays again; move it back to examples/sessions/ and drop its manifest entry")
            continue
        if res.get("replay_status") == "error":
            problems.append(f"{rel}: replay errored instead of diverging: {res['error']}")
            continue
        drift = []
        if entry.get("sha256") != sha:
            drift.append(f"sha256 {entry.get('sha256')} -> {sha}")
        if entry.get("first_divergent_seq") != res["first_divergent_seq"]:
            drift.append(f"first_divergent_seq {entry.get('first_divergent_seq')} -> {res['first_divergent_seq']}")
        if drift and update:
            entry["sha256"] = sha
            entry["first_divergent_seq"] = res["first_divergent_seq"]
            changed = True
            print(f"re-pin  {rel}: {'; '.join(drift)}", file=out)
        elif drift:
            problems.append(
                f"{rel}: legacy trace drifted ({'; '.join(drift)}). First rejection now: "
                f"{res['first_rejection'] or '(none)'}. Check the reason in {MANIFEST}, then run --update."
            )
        else:
            print(f"legacy  {rel}: diverges at seq {res['first_divergent_seq']} (as pinned)", file=out)

    for name in sorted(set(entries) - legacy_seen):
        problems.append(f"{MANIFEST}: entry {name} has no committed trace in {LEGACY_DIR}/")

    if update and changed:
        (repo / MANIFEST).write_text(json.dumps(manifest, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--update", action="store_true", help="re-pin sha256 and first_divergent_seq for existing entries")
    args = parser.parse_args(argv)
    try:
        problems = check(repo_root(), update=args.update)
    except TraceCheckError as exc:
        print(f"trace replay: {exc}", file=sys.stderr)
        return 1
    for p in problems:
        print(f"trace replay: {p}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
