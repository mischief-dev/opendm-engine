"""Private gateway state: SQLite (testers, invites, sessions, run tokens, runs, calls, feedback) + an append-only
JSONL audit log (#182).

Secrets (invite codes, session secrets, run bearers, child keys) are stored only as SHA-256 hashes. They are 128- or
256-bit random values, so a fast hash is enough: there is nothing to brute-force. The audit log records events,
counts and costs, never prompt or completion content, never a secret.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS testers (
    id TEXT PRIMARY KEY,
    handle TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    revoked_at INTEGER
);
CREATE TABLE IF NOT EXISTS invites (
    code_hash TEXT PRIMARY KEY,
    handle TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    redeemed_at INTEGER,
    tester_id TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
    hash TEXT PRIMARY KEY,
    tester_id TEXT NOT NULL REFERENCES testers(id),
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS token_grants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tester_id TEXT NOT NULL REFERENCES testers(id),
    granted_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    source TEXT NOT NULL,
    spent_run_id TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    tester_id TEXT NOT NULL REFERENCES testers(id),
    bearer_hash TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    ended_at INTEGER,
    end_reason TEXT,
    calls INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    feedback_state TEXT NOT NULL DEFAULT 'none',
    question_json TEXT,
    token_grant_id INTEGER,
    capped INTEGER NOT NULL DEFAULT 0,
    child_key_hash TEXT,
    game_id TEXT
);
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    tester_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    prompt_tokens INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    status INTEGER NOT NULL,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    call_kind TEXT,
    model TEXT
);
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL UNIQUE REFERENCES runs(run_id),
    tester_id TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    ratings_json TEXT NOT NULL,
    text TEXT NOT NULL,
    question_json TEXT NOT NULL,
    answer_text TEXT NOT NULL,
    norm_text TEXT NOT NULL,
    aborted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS invite_attempts (
    ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS invite_attempts_ts ON invite_attempts(ts);
CREATE INDEX IF NOT EXISTS calls_ts ON calls(ts);
CREATE INDEX IF NOT EXISTS calls_tester_ts ON calls(tester_id, ts);
CREATE INDEX IF NOT EXISTS runs_tester ON runs(tester_id, created_at);
CREATE INDEX IF NOT EXISTS runs_tester_game ON runs(tester_id, game_id, created_at);
"""

DAY = 86400

# Columns added after a release. CREATE TABLE IF NOT EXISTS leaves an existing table alone, so each is added with
# ALTER TABLE when PRAGMA table_info lacks it (#195 MF2). Without it, record_call would fail AFTER the provider call
# and the spend would go unledgered.
MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("calls", "cached_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("runs", "game_id", "TEXT"),
    ("calls", "call_kind", "TEXT"),
    ("calls", "model", "TEXT"),  # opendm CoS 5614: the model that ran
)


def sha256_hex(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def utc_day_start(ts: int) -> int:
    return ts - (ts % DAY)


class AuditLog:
    """Append-only JSONL. One line per event; flushed and fsynced on every write."""

    FORBIDDEN_KEYS = frozenset({"secret", "code", "cookie", "token", "bearer", "key", "prompt", "completion", "messages"})

    def __init__(self, path: Path, clock: Callable[[], float]) -> None:
        self.path = path
        self._clock = clock
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, event: str, **fields: Any) -> None:
        bad = self.FORBIDDEN_KEYS.intersection(fields)
        if bad:  # programming error: never log a secret or content
            raise ValueError(f"audit fields must not include {sorted(bad)}")
        line = json.dumps({"ts": int(self._clock()), "event": event, **fields}, sort_keys=True, ensure_ascii=True)
        with self._lock:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, (line + "\n").encode("ascii"))
                os.fsync(fd)
            finally:
                os.close(fd)


class Store:
    def __init__(self, db_path: Path, clock: Callable[[], float] = time.time) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._migrate()
        self._db.executescript(SCHEMA)
        self._migrate()
        try:
            os.chmod(db_path, 0o600)
        except OSError:  # pragma: no cover
            pass

    def _migrate(self) -> None:
        for table, column, ddl in MIGRATIONS:
            cols = {str(r[1]) for r in self._db.execute(f"PRAGMA table_info({table})")}
            if cols and column not in cols:
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def now(self) -> int:
        return int(self.clock())

    # ---- transactions

    def tx(self) -> _Tx:
        return _Tx(self)

    def q(self, sql: str, args: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._db.execute(sql, args))

    def one(self, sql: str, args: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql: str, args: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._db.execute(sql, args)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ---- testers, invites, sessions

    def create_invite(self, handle: str, ttl_days: int) -> str:
        code = secrets.token_urlsafe(16)  # 128 bits
        now = self.now()
        self.x(
            "INSERT INTO invites(code_hash, handle, created_at, expires_at) VALUES (?,?,?,?)",
            (sha256_hex(code), handle, now, now + ttl_days * DAY),
        )
        return code

    def invite_attempt_allowed(self, per_hour: int) -> bool:
        """Global /i/ limiter, persisted so a restart doesn't reset it (#190). Stores timestamps only, never IPs."""
        now = self.now()
        with self.tx():
            self.x("DELETE FROM invite_attempts WHERE ts<=?", (now - 3600,))
            row = self.one("SELECT COUNT(*) AS n FROM invite_attempts")
            if row is not None and int(row["n"]) >= per_hour:
                return False
            self.x("INSERT INTO invite_attempts(ts) VALUES (?)", (now,))
            return True

    def tester_count(self) -> int:
        row = self.one("SELECT COUNT(*) AS n FROM testers WHERE revoked_at IS NULL")
        return int(row["n"]) if row else 0

    def redeem_invite(self, code: str, *, max_testers: int, session_ttl_days: int, start_tokens: int,
                      token_ttl_days: int) -> tuple[str, str] | None:
        """Single use. Returns (tester_id, session_secret) or None. The tester is created on first redeem; a
        re-issued invite for an existing handle starts a new session for the same tester (lost cookie)."""
        h = sha256_hex(code)
        now = self.now()
        with self.tx():
            inv = self.one("SELECT * FROM invites WHERE code_hash=?", (h,))
            if inv is None or inv["redeemed_at"] is not None or int(inv["expires_at"]) <= now:
                return None
            tester = self.one("SELECT * FROM testers WHERE handle=?", (inv["handle"],))
            if tester is not None and tester["revoked_at"] is not None:
                return None
            if tester is None:
                if self.tester_count() >= max_testers:
                    return None
                tester_id = "t_" + secrets.token_urlsafe(9)
                self.x("INSERT INTO testers(id, handle, created_at) VALUES (?,?,?)", (tester_id, inv["handle"], now))
                for _ in range(start_tokens):
                    self.x(
                        "INSERT INTO token_grants(tester_id, granted_at, expires_at, source) VALUES (?,?,?,?)",
                        (tester_id, now, now + token_ttl_days * DAY, "start"),
                    )
            else:
                tester_id = str(tester["id"])
            self.x("UPDATE invites SET redeemed_at=?, tester_id=? WHERE code_hash=?", (now, tester_id, h))
            secret = secrets.token_urlsafe(32)  # 256 bits
            self.x(
                "INSERT INTO sessions(hash, tester_id, created_at, expires_at) VALUES (?,?,?,?)",
                (sha256_hex(secret), tester_id, now, now + session_ttl_days * DAY),
            )
            return tester_id, secret

    def session_tester(self, secret: str) -> str | None:
        row = self.one(
            "SELECT s.tester_id, s.expires_at, t.revoked_at FROM sessions s JOIN testers t ON t.id=s.tester_id "
            "WHERE s.hash=?",
            (sha256_hex(secret),),
        )
        if row is None or row["revoked_at"] is not None or int(row["expires_at"]) <= self.now():
            return None
        return str(row["tester_id"])

    def revoke_tester(self, tester_id: str) -> bool:
        with self.tx():
            cur = self.x("UPDATE testers SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (self.now(), tester_id))
            self.x("DELETE FROM sessions WHERE tester_id=?", (tester_id,))
            self.x(
                "UPDATE runs SET ended_at=?, end_reason='revoked' WHERE tester_id=? AND ended_at IS NULL",
                (self.now(), tester_id),
            )
            return cur.rowcount > 0

    def create_tester(self, handle: str, *, start_tokens: int, token_ttl_days: int) -> str:
        """A tester without an invite (operator tooling only, e.g. calibrate). Revoke it when done."""
        tester_id = "t_" + secrets.token_urlsafe(9)
        now = self.now()
        with self.tx():
            self.x("INSERT INTO testers(id, handle, created_at) VALUES (?,?,?)", (tester_id, handle, now))
            for _ in range(start_tokens):
                self.x("INSERT INTO token_grants(tester_id, granted_at, expires_at, source) VALUES (?,?,?,?)",
                       (tester_id, now, now + token_ttl_days * DAY, "operator"))
        return tester_id

    def tester_by_handle(self, handle: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM testers WHERE handle=?", (handle,))

    # ---- run tokens

    def token_balance(self, tester_id: str) -> int:
        row = self.one(
            "SELECT COUNT(*) AS n FROM token_grants WHERE tester_id=? AND spent_run_id IS NULL AND expires_at>?",
            (tester_id, self.now()),
        )
        return int(row["n"]) if row else 0

    def grant_token(self, tester_id: str, *, cap: int, ttl_days: int, source: str) -> bool:
        with self.tx():
            if self.token_balance(tester_id) >= cap:
                return False
            now = self.now()
            self.x(
                "INSERT INTO token_grants(tester_id, granted_at, expires_at, source) VALUES (?,?,?,?)",
                (tester_id, now, now + ttl_days * DAY, source),
            )
            return True

    def spend_token(self, tester_id: str, run_id: str) -> bool:
        row = self.one(
            "SELECT id FROM token_grants WHERE tester_id=? AND spent_run_id IS NULL AND expires_at>? "
            "ORDER BY expires_at, id LIMIT 1",
            (tester_id, self.now()),
        )
        if row is None:
            return False
        self.x("UPDATE token_grants SET spent_run_id=? WHERE id=?", (run_id, int(row["id"])))
        self.x("UPDATE runs SET token_grant_id=? WHERE run_id=?", (int(row["id"]), run_id))
        return True

    def refund_token(self, run_id: str, *, even_with_calls: bool = False) -> bool:
        """Give a run's token back: when it made no model calls, or (even_with_calls) when it ended in an error."""
        r = self.run(run_id)
        if r is None or r["token_grant_id"] is None or (int(r["calls"]) > 0 and not even_with_calls):
            return False
        cur = self.x("UPDATE token_grants SET spent_run_id=NULL WHERE id=? AND spent_run_id=?",
                     (int(r["token_grant_id"]), run_id))
        return cur.rowcount > 0

    # ---- runs and calls

    def pending_feedback_run(self, tester_id: str) -> sqlite3.Row | None:
        """The ended AI-seat run that made calls and still owes feedback (it locks the next run)."""
        return self.one(
            "SELECT * FROM runs WHERE tester_id=? AND ended_at IS NOT NULL AND calls>0 AND feedback_state='owed' "
            "ORDER BY created_at LIMIT 1",
            (tester_id,),
        )

    def open_run(self, tester_id: str, game_id: str | None = None) -> sqlite3.Row | None:
        if game_id is None:
            return self.one(
                "SELECT * FROM runs WHERE tester_id=? AND game_id IS NULL AND ended_at IS NULL "
                "ORDER BY created_at LIMIT 1",
                (tester_id,),
            )
        return self.one(
            "SELECT * FROM runs WHERE tester_id=? AND game_id=? AND ended_at IS NULL ORDER BY created_at LIMIT 1",
            (tester_id, game_id),
        )

    def create_run(self, tester_id: str, kind: str, ttl_s: int, child_key_hash: str,
                   *, game_id: str | None = None) -> tuple[str, str]:
        """A new AI-seat run with a fresh bearer. Returns (run_id, bearer); only the bearer's hash is kept."""
        run_id = "r_" + secrets.token_urlsafe(16)  # 22 url-safe chars
        bearer = secrets.token_urlsafe(32)
        now = self.now()
        self.x(
            "INSERT INTO runs(run_id, tester_id, bearer_hash, kind, created_at, expires_at, child_key_hash, game_id) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (run_id, tester_id, sha256_hex(bearer), kind, now, now + ttl_s, child_key_hash, game_id),
        )
        return run_id, bearer

    def reattach_run(self, run_id: str, child_key_hash: str) -> str:
        """Hand an open run to a respawned child: a new bearer (the old one stops working), no token spent."""
        bearer = secrets.token_urlsafe(32)
        self.x("UPDATE runs SET bearer_hash=?, child_key_hash=? WHERE run_id=?",
               (sha256_hex(bearer), child_key_hash, run_id))
        return bearer

    def mark_capped(self, run_id: str) -> None:
        self.x("UPDATE runs SET capped=1 WHERE run_id=?", (run_id,))

    def run(self, run_id: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM runs WHERE run_id=?", (run_id,))

    def run_by_bearer(self, bearer: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM runs WHERE bearer_hash=?", (sha256_hex(bearer),))

    def game_spend(self, game_id: str) -> float | None:
        """What a game's broker runs cost in all (USD), or None when it has no run here."""
        row = self.one("SELECT COUNT(*) AS n, COALESCE(SUM(cost_usd),0) AS c FROM runs WHERE game_id=?", (game_id,))
        return float(row["c"]) if row and int(row["n"]) else None

    def runs_today(self, tester_id: str) -> int:
        row = self.one("SELECT COUNT(*) AS n FROM runs WHERE tester_id=? AND created_at>=?",
                       (tester_id, utc_day_start(self.now())))
        return int(row["n"]) if row else 0

    def spent_today(self, tester_id: str | None = None, *, lane: Collection[str] | None = None,
                    paid: bool = False) -> float:
        """Today's spend: one tester's, or everyone's. opendm CoS 6172: with ``lane`` (the paid lane's
        tester ids), only theirs (``paid``) or everyone else's."""
        start = utc_day_start(self.now())
        if tester_id is None and lane is not None:
            ids = sorted(lane)
            marks = ",".join("?" * len(ids))
            if paid:
                if not ids:
                    return 0.0
                row = self.one(f"SELECT COALESCE(SUM(cost_usd),0) AS c FROM calls WHERE ts>=? AND tester_id IN ({marks})",
                               (start, *ids))
            elif ids:
                row = self.one("SELECT COALESCE(SUM(cost_usd),0) AS c FROM calls WHERE ts>=? "
                               f"AND (tester_id IS NULL OR tester_id NOT IN ({marks}))", (start, *ids))
            else:
                row = self.one("SELECT COALESCE(SUM(cost_usd),0) AS c FROM calls WHERE ts>=?", (start,))
        elif tester_id is None:
            row = self.one("SELECT COALESCE(SUM(cost_usd),0) AS c FROM calls WHERE ts>=?", (start,))
        else:
            row = self.one("SELECT COALESCE(SUM(cost_usd),0) AS c FROM calls WHERE tester_id=? AND ts>=?",
                           (tester_id, start))
        return float(row["c"]) if row else 0.0

    def run_calls(self, run_id: str, after: int, limit: int) -> list[dict[str, Any]]:
        """opendm CoS 5614: one run's ledger rows with id > ``after``, oldest first."""
        rows = self.q(
            "SELECT id, ts, model, call_kind, status, prompt_tokens, cached_tokens, completion_tokens, cost_usd "
            "FROM calls WHERE run_id=? AND id>? ORDER BY id LIMIT ?", (run_id, int(after), int(limit)))
        return [dict(r) for r in rows]

    def record_call(self, run_id: str, tester_id: str, prompt_tokens: int, completion_tokens: int, cost: float,
                    status: int, cached_tokens: int = 0, call_kind: str | None = None,
                    model: str | None = None) -> None:
        with self.tx():
            self.x(
                "INSERT INTO calls(run_id, tester_id, ts, prompt_tokens, completion_tokens, cost_usd, status, "
                "cached_tokens, call_kind, model) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (run_id, tester_id, self.now(), prompt_tokens, completion_tokens, cost, status, cached_tokens,
                 call_kind, model),
            )
            self.x(
                "UPDATE runs SET calls=calls+1, prompt_tokens=prompt_tokens+?, completion_tokens=completion_tokens+?, "
                "cost_usd=cost_usd+? WHERE run_id=?",
                (prompt_tokens, completion_tokens, cost, run_id),
            )

    def set_question(self, run_id: str, question: dict[str, Any] | None, state: str | None = None) -> None:
        self.x("UPDATE runs SET question_json=? WHERE run_id=?",
               (json.dumps(question, sort_keys=True) if question is not None else None, run_id))
        if state is not None:
            self.x("UPDATE runs SET feedback_state=? WHERE run_id=?", (state, run_id))

    def end_run(self, run_id: str, reason: str, feedback_state: str = "none") -> sqlite3.Row | None:
        """Idempotent: the first end wins. `feedback_state` is 'owed' or 'none' (the broker decides)."""
        with self.tx():
            r = self.run(run_id)
            if r is None:
                return None
            if r["ended_at"] is None:
                self.x("UPDATE runs SET ended_at=?, end_reason=?, feedback_state=? WHERE run_id=?",
                       (self.now(), reason, feedback_state, run_id))
            return self.run(run_id)

    def expire_runs(self) -> list[str]:
        rows = self.q("SELECT run_id FROM runs WHERE ended_at IS NULL AND expires_at<=?", (self.now(),))
        out = []
        for r in rows:
            out.append(str(r["run_id"]))
        return out


class _Tx:
    def __init__(self, store: Store) -> None:
        self.s = store
        self.depth_owner = False

    def __enter__(self) -> _Tx:
        self.s._lock.acquire()
        if not self.s._db.in_transaction:
            self.s._db.execute("BEGIN IMMEDIATE")
            self.depth_owner = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            if self.depth_owner:
                self.s._db.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            self.s._lock.release()
