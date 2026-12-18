# Legacy-engine traces

These six traces were recorded on an older engine. A later rules fix rejects one of their recorded intents, so on
`main` each one replays to a different game, and `deterministic_match` is false. They are kept as records of the
games that found those bugs, not as replay fixtures. They're outside the `examples/sessions/*.trace.json` glob
that `TestCommittedTracesReplay` and the `#/replay` index use. The `#/replay` viewer can still open them through its
file picker.

They can't be regenerated. Their intents came from an LLM or a person, so a new recording would be a different game.
Teaching replay to run old traces on the old rules would mean keeping the bugs in the engine.

[`manifest.json`](manifest.json) gives each trace a reason, the rules issues, its SHA-256, and the `seq` of the first
action the current engine no longer reproduces. `scripts/check_trace_replay.py` runs in CI through
`tests/test_trace_replay_199.py` (#199). It fails when:

- a committed trace outside this folder doesn't replay;
- a trace here has no manifest entry, or an entry has no trace;
- a trace here is edited;
- a trace here replays again (move it back to `examples/sessions/`);
- a trace's first divergence moves, which means an engine change reached what that game exercises.

After an engine change moves a divergence, read the rejection the check prints. Update the entry's `reason` if
needed, then re-pin it:

```sh
PYTHONPATH=src python3 scripts/check_trace_replay.py --update
```

`--update` only re-pins existing entries. A new legacy trace needs a hand-written `reason` and `issues` first.
