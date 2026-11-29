"""Retention purge (#190, design v2 data policy).

- Traces and feedback: purged once `retention.after_playtest_days` have passed since `retention.playtest_end`. The
  purge removes every tester's trace files and the feedback rows, plus each run's stored decision question. Run and
  call counts and costs stay, since they hold no content.
- Audit log: lines older than `retention.audit_days` are dropped on a rolling basis. The file is rewritten atomically
  (a temp file at 0600, then rename) under the audit lock, so a concurrent write is never lost.

The housekeeping loop runs it hourly; `srd-gateway purge [--dry-run]` runs it on demand.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .config import GatewayConfig
from .store import AuditLog, Store

DAY = 86400


def purge(config: GatewayConfig, store: Store, audit: AuditLog, *, dry_run: bool = False) -> dict[str, Any]:
    now = store.now()
    report: dict[str, Any] = {"dry_run": dry_run, "traces": 0, "feedback": 0, "audit_lines": 0,
                              "playtest_purge_due": False}
    due = config.retention.playtest_purge_after()
    if due is not None and now >= due:
        report["playtest_purge_due"] = True
        testers_dir = config.data_dir / "testers"
        traces = [p for p in testers_dir.glob("*/traces/*.json") if p.is_file() and not p.is_symlink()] \
            if testers_dir.is_dir() else []
        row = store.one("SELECT COUNT(*) AS n FROM feedback")
        report["traces"] = len(traces)
        report["feedback"] = int(row["n"]) if row else 0
        if not dry_run:
            for p in traces:
                p.unlink(missing_ok=True)
            with store.tx():
                store.x("DELETE FROM feedback")
                store.x("UPDATE runs SET question_json=NULL")
    report["audit_lines"] = _purge_audit(audit, now - config.retention.audit_days * DAY, dry_run=dry_run)
    if not dry_run and (report["traces"] or report["feedback"] or report["audit_lines"]):
        audit.write("purge", traces=report["traces"], feedback=report["feedback"], audit_lines=report["audit_lines"])
    return report


def _purge_audit(audit: AuditLog, cutoff: int, *, dry_run: bool) -> int:
    path: Path = audit.path
    with audit._lock:  # noqa: SLF001 - the writer's own lock, so no append is lost mid-rewrite
        if not path.is_file():
            return 0
        kept: list[str] = []
        dropped = 0
        with path.open(encoding="ascii", errors="replace") as fh:
            for line in fh:
                try:
                    ts = int(json.loads(line).get("ts", 0))
                except (ValueError, AttributeError, TypeError):
                    ts = cutoff  # keep malformed lines rather than silently losing evidence
                if ts < cutoff:
                    dropped += 1
                else:
                    kept.append(line if line.endswith("\n") else line + "\n")
        if dropped and not dry_run:
            tmp = path.with_suffix(".jsonl.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, "".join(kept).encode("ascii"))
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, path)
        return dropped
