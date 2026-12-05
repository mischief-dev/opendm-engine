"""The opendm.dev demo's limit backstop (CoS 4935 D2b).

The session process (opendm.demo.child) enforces its own limit when a turn is offered. This is
the outside guarantee, which holds even if the session process hangs mid-turn:

- each session has a wall-clock deadline (its ``wall_clock`` limit, if it has one, and never
  later than the run's deadline); when it passes, the child gets SIGTERM (it flushes its save to
  the outbox and exits), then SIGKILL after a grace period;
- the run as a whole has a deadline and a session cap; once the deadline passes the run is dead,
  and that is written to a state file, so a gateway restarted afterwards stays dead (503).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

KILL_GRACE_S = 10.0


class RunState:
    """The run's deadline and session count, persisted in ``path`` (JSON, mode 600).

    The deadline is wall-clock (epoch seconds), so it survives a restart. Once dead, dead."""

    def __init__(self, path: Path, *, deadline_epoch: float, session_cap: int,
                 clock: Callable[[], float] = time.time) -> None:
        self.path, self.clock = Path(path), clock
        self._lock = threading.Lock()
        if self.path.exists():
            st = json.loads(self.path.read_text())
            self.deadline, self.cap = float(st["deadline_epoch"]), int(st["session_cap"])
            self.sessions, self.dead = int(st["sessions"]), bool(st["dead"])
        else:
            self.deadline, self.cap, self.sessions, self.dead = float(deadline_epoch), int(session_cap), 0, False
            self._save()
        self.check()

    def _save(self) -> None:
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"deadline_epoch": self.deadline, "session_cap": self.cap,
                       "sessions": self.sessions, "dead": self.dead}, f)
        os.replace(tmp, self.path)

    def check(self) -> bool:
        """True while the run is alive; marks it dead (for good) once the deadline passes."""
        with self._lock:
            if not self.dead and self.clock() >= self.deadline:
                self.dead = True
                self._save()
            return not self.dead

    def remaining_s(self) -> float:
        return max(0.0, self.deadline - self.clock())

    def claim(self) -> bool:
        """Count one new session against the cap; False if the run is dead or full."""
        if not self.check():
            return False
        with self._lock:
            if self.sessions >= self.cap:
                return False
            self.sessions += 1
            self._save()
            return True

    def release(self) -> None:
        """Give back the unit of a session that never started (CoS 5298); never below zero."""
        with self._lock:
            if self.sessions > 0:
                self.sessions -= 1
                self._save()


class Backstop:
    """Stops one child at its deadline: SIGTERM, then SIGKILL after ``grace`` seconds.
    ``on_fire`` is called (once) when the deadline passes, before the signal."""

    def __init__(self, proc: subprocess.Popen, deadline_monotonic: float, *,
                 on_fire: Callable[[], None] | None = None, grace: float = KILL_GRACE_S) -> None:
        self.proc, self.deadline, self.on_fire, self.grace = proc, deadline_monotonic, on_fire, grace
        self.fired = threading.Event()
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def cancel(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            left = self.deadline - time.monotonic()
            if left <= 0:
                break
            self._stop.wait(min(left, 0.25))
        if self._stop.is_set() or self.proc.poll() is not None:
            return
        self.fired.set()
        if self.on_fire:
            self.on_fire()
        try:
            self.proc.send_signal(signal.SIGTERM)
            self.proc.wait(timeout=self.grace)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        except ProcessLookupError:
            pass


def session_deadline(limit: dict, run: RunState, now_monotonic: float) -> float:
    """Monotonic deadline for a new session: its wall_clock limit, capped by the run's."""
    left = run.remaining_s()
    if limit.get("limit_type") == "wall_clock":
        left = min(left, float(limit["limit_value"]))
    return now_monotonic + left
