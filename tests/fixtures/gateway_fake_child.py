"""A stand-in for `srd-web --gateway` (contract v1, #181/#182) used by the gateway tests.

It reports what it receives (headers, env keys, argv, HOME) so tests can prove what the gateway forwards, and it
drives the broker run flow (/runs -> /v1/chat/completions -> /end) on request. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--gateway", action="store_true")
ap.add_argument("--public-origin", required=True)
ap.add_argument("--port", type=int, required=True)
ap.add_argument("--save", required=True)
ap.add_argument("--resume")
ap.add_argument("--trace-dir", required=True)
ap.add_argument("--builder", action="store_true")
args = ap.parse_args()

TOKEN = os.environ.pop("SRD_WEB_TOKEN")
BROKER = os.environ["SRD_BROKER_URL"]
CHILD_KEY = os.environ["SRD_BROKER_CHILD_KEY"]
ENV_KEYS = sorted(os.environ)


def broker(path: str, body: dict, bearer: str) -> tuple[int, dict]:
    req = urllib.request.Request(BROKER + path if not path.startswith("http") else path,
                                 data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {bearer}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        return

    def _json(self, status, payload, extra=None):
        b = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def _auth(self):
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self._json(401, {"error": "token"})
            return False
        return True

    def do_GET(self):
        if self.path == "/healthz":
            self._json(200, {"ok": True})
            return
        if not self._auth():
            return
        if self.path == "/echo":
            self._json(200, {"headers": dict(self.headers.items()), "env_keys": ENV_KEYS, "argv": sys.argv,
                             "home": os.environ.get("HOME"), "port": args.port, "resume": args.resume},
                       {"Set-Cookie": "child=1", "Server": "fake-child/1"})
            return
        if self.path.startswith("/slow"):
            import time

            time.sleep(float(self.path.split("=", 1)[1]) if "=" in self.path else 2.0)
            self._json(200, {"slow": True})
            return
        self._json(404, {"error": "nope"})

    def do_POST(self):
        if not self._auth():
            return
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path != "/api/ai-run":
            self._json(404, {"error": "nope"})
            return
        st, run = broker("/runs", {"kind": "encounter", "seats": {"pc-a": "llm"}}, CHILD_KEY)
        if st != 200:
            self._json(st, run)
            return
        statuses = []
        for _ in range(int(body.get("calls", 1))):
            cs, _out = broker(run["base_url"] + "/chat/completions", {
                "model": "something-else", "max_tokens": 99999, "tools": [{"type": "function"}],
                "messages": [{"role": "system", "content": "x" * int(body.get("prompt_chars", 100))},
                             {"role": "user", "content": "go"}]}, run["run_bearer"])
            statuses.append(cs)
            if cs != 200:
                break
        aborted = any(s != 200 for s in statuses)
        if body.get("write_trace", True) and not aborted:
            trace = {"actions": [
                {"seq": 1, "round": 1, "actor_id": "pc-a", "actor_name": "Kaelen", "driver": "llm:gateway",
                 "intent": {"type": "attack", "actor_id": "pc-a", "target_id": "gob"}},
                {"seq": 2, "round": 1, "actor_id": "gob", "actor_name": "Goblin", "driver": "heuristic-tactical",
                 "intent": {"type": "move", "actor_id": "gob"}}]}
            Path(args.trace_dir, f"{run['run_id']}.trace.json").write_text(json.dumps(trace))
        end_body = {"outcome": "aborted", "reason": "cap_reached"} if aborted else {
            "outcome": "finished", "trace_file": f"{run['run_id']}.trace.json"}
        end_body = body.get("end_body", end_body)
        es, end = (None, None) if body.get("skip_end") else broker(f"/runs/{run['run_id']}/end", end_body, CHILD_KEY)
        self._json(200, {"run": {k: run[k] for k in ("run_id", "model", "base_url", "budget_usd")},
                         "run_bearer": run["run_bearer"], "statuses": statuses, "end": [es, end]})


def on_term(signum, frame):
    Path(args.save).write_text(json.dumps({"saved": True}))
    os._exit(0)


signal.signal(signal.SIGTERM, on_term)
srv = ThreadingHTTPServer(("127.0.0.1", args.port), H)
print(f"srd-web: gateway child on 127.0.0.1:{args.port} for {args.public_origin}", flush=True)
srv.serve_forever()
