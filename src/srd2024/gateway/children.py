"""One `srd-web --gateway` child per tester, on 127.0.0.1 only (#182, contract v1 with #181).

- Spawned on the tester's first proxied request, with a random port, its own bearer token (`SRD_WEB_TOKEN`) and
  broker child key (`SRD_BROKER_CHILD_KEY`). Only the gateway holds them.
- Minimal environment: PATH, LANG, HOME=<tester dir>, SRD2024_RULES and the SRD_* vars. Never the gateway's own
  environment, so the provider key can't leak into a child.
- Resource limits via `launch_child` (address space, CPU seconds, open files, file size, no core dumps), and its own
  session/process group so a kill takes everything it started.
- Ready when `GET /healthz` answers 200. SIGTERM (auto-save) on idle reap, revoke or kill; SIGKILL after the grace.
"""

from __future__ import annotations

import http.client
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .config import GatewayConfig
from .store import AuditLog, sha256_hex

MAX_LOG_BYTES = 1024 * 1024
CHILD_FSIZE_MB = 64


@dataclass
class Child:
    tester_id: str
    port: int
    token: str
    key_hash: str
    proc: subprocess.Popen[bytes]
    tdir: Path
    last_active: float = field(default_factory=time.time)

    def alive(self) -> bool:
        return self.proc.poll() is None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def tester_dir(config: GatewayConfig, tester_id: str) -> Path:
    if not tester_id.startswith("t_") or not all(c.isalnum() or c in "_-" for c in tester_id):
        raise ValueError("bad tester id")
    return config.data_dir / "testers" / tester_id


class ChildManager:
    def __init__(self, config: GatewayConfig, audit: AuditLog, *, broker_url: Callable[[], str],
                 clock: Callable[[], float] = time.time) -> None:
        self.config = config
        self.audit = audit
        self.broker_url = broker_url
        self.clock = clock
        self._lock = threading.RLock()
        self._children: dict[str, Child] = {}
        self._spawn_locks: dict[str, threading.Lock] = {}

    # ---- lookup

    def get(self, tester_id: str) -> Child | None:
        with self._lock:
            c = self._children.get(tester_id)
            if c is not None and not c.alive():
                self._children.pop(tester_id, None)
                self.audit.write("child_exit", tester=tester_id, returncode=c.proc.returncode)
                return None
            return c

    def tester_for_key(self, child_key: str) -> str | None:
        h = sha256_hex(child_key)
        with self._lock:
            for c in self._children.values():
                if secrets.compare_digest(c.key_hash, h) and c.alive():
                    return c.tester_id
        return None

    def live_testers(self) -> list[str]:
        with self._lock:
            return [tid for tid, c in self._children.items() if c.alive()]

    def live_count(self) -> int:
        with self._lock:
            return sum(1 for c in self._children.values() if c.alive())

    def touch(self, tester_id: str) -> None:
        with self._lock:
            c = self._children.get(tester_id)
            if c is not None:
                c.last_active = self.clock()

    # ---- spawn

    def get_or_spawn(self, tester_id: str) -> Child | None:
        """The tester's live child, spawning it if needed. None when at max_children or the spawn fails."""
        c = self.get(tester_id)
        if c is not None:
            return c
        with self._lock:
            lock = self._spawn_locks.setdefault(tester_id, threading.Lock())
        with lock:  # one spawn per tester at a time; other testers aren't blocked
            c = self.get(tester_id)
            if c is not None:
                return c
            if self.live_count() >= self.config.limits.max_children:
                self.audit.write("child_refused", tester=tester_id, reason="max_children")
                return None
            for _attempt in range(3):
                c = self._spawn(tester_id)
                if c is not None:
                    with self._lock:
                        self._children[tester_id] = c
                    return c
            self.audit.write("child_refused", tester=tester_id, reason="spawn_failed")
            return None

    def _command(self, tdir: Path, port: int) -> list[str]:
        cfg = self.config
        save = tdir / "save.json"
        cmd = list(cfg.srd_web_cmd) + [
            "--gateway", "--public-origin", cfg.public_origin, "--port", str(port),
            "--save", str(save), "--trace-dir", str(tdir / "traces"),
        ]
        if save.is_file():
            cmd += ["--resume", str(save)]
        if cfg.builder:
            cmd += ["--builder"]
        if cfg.narrator != "off":
            cmd += ["--narrator", cfg.narrator]
        lim = cfg.limits
        return [sys.executable, "-m", "srd2024.gateway.launch_child", str(lim.child_mem_mb), str(lim.child_cpu_s),
                str(lim.child_nofile), str(CHILD_FSIZE_MB), "--", *cmd]

    def child_env(self, tdir: Path, token: str, child_key: str) -> dict[str, str]:
        src = str(Path(__file__).resolve().parents[2])  # .../src, so launch_child is importable
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "HOME": str(tdir),
            "PYTHONPATH": src,
            "PYTHONDONTWRITEBYTECODE": "1",
            "SRD_WEB_TOKEN": token,
            "SRD_BROKER_URL": self.broker_url(),
            "SRD_BROKER_CHILD_KEY": child_key,
        }
        if self.config.rules_path:
            env["SRD2024_RULES"] = self.config.rules_path
        return env

    def _spawn(self, tester_id: str) -> Child | None:
        tdir = tester_dir(self.config, tester_id)
        (tdir / "traces").mkdir(parents=True, exist_ok=True)
        os.chmod(tdir, 0o700)
        log = tdir / "child.log"
        if log.exists() and log.stat().st_size > MAX_LOG_BYTES:
            log.replace(tdir / "child.log.1")
        port = _free_port()
        token = secrets.token_urlsafe(32)
        child_key = secrets.token_urlsafe(32)
        logf = open(log, "ab")  # noqa: SIM115 - handed to the child
        try:
            proc = subprocess.Popen(
                self._command(tdir, port),
                cwd=str(tdir),
                env=self.child_env(tdir, token, child_key),
                stdin=subprocess.DEVNULL,
                stdout=logf,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            logf.close()
        child = Child(tester_id, port, token, sha256_hex(child_key), proc, tdir, last_active=self.clock())
        if self._wait_ready(child):
            self.audit.write("child_spawn", tester=tester_id, port=port, pid=proc.pid)
            return child
        self._terminate(child, reason="not_ready")
        return None

    def _wait_ready(self, child: Child) -> bool:
        deadline = time.monotonic() + self.config.limits.child_start_timeout_s
        while time.monotonic() < deadline:
            if not child.alive():
                return False
            try:
                conn = http.client.HTTPConnection("127.0.0.1", child.port, timeout=1.0)
                conn.request("GET", "/healthz", headers={"Host": f"127.0.0.1:{child.port}"})
                ok = conn.getresponse().status == 200
                conn.close()
                if ok:
                    return True
            except OSError:
                pass
            time.sleep(0.05)
        return False

    # ---- stop

    def _terminate(self, child: Child, *, reason: str) -> None:
        if child.alive():
            try:
                os.killpg(child.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                child.proc.wait(timeout=self.config.limits.child_term_grace_s)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(child.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.proc.wait(timeout=5)
        self.audit.write("child_stop", tester=child.tester_id, reason=reason, returncode=child.proc.returncode)

    def stop(self, tester_id: str, *, reason: str) -> bool:
        with self._lock:
            c = self._children.pop(tester_id, None)
        if c is None:
            return False
        self._terminate(c, reason=reason)
        return True

    def stop_all(self, *, reason: str) -> int:
        with self._lock:
            kids = list(self._children.values())
            self._children.clear()
        threads = [threading.Thread(target=self._terminate, args=(c,), kwargs={"reason": reason}) for c in kids]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return len(kids)

    def reap_idle(self) -> list[str]:
        now = self.clock()
        with self._lock:
            idle = [tid for tid, c in self._children.items()
                    if not c.alive() or now - c.last_active >= self.config.limits.idle_reap_s]
        for tid in idle:
            self.stop(tid, reason="idle")
        return idle
