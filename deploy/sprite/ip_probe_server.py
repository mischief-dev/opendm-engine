#!/usr/bin/env python3
"""H1 (#189) client-IP probe: which proxy header, if any, can be trusted for the client IP?

Never run by hand: deploy/sprite/public_window.sh runs both halves and guarantees the URL goes private again.

- Server (INSIDE the throwaway Sprite, as the `ipprobe` service on port 8080):
      ip_probe_server.py --serve [--max-requests 2] [--deadline 60]
  It answers at most --max-requests GETs, then exits; it also exits at the deadline. It never runs forever. Each
  answer echoes the request's headers as ORDERED [name, value] pairs, so duplicates survive.
- Client (OUTSIDE, from the operator's machine):
      ip_probe_server.py --client https://srdtest-dryrun-<org>.sprites.app <your-public-ip>
  It sends one plain GET and one with every candidate header forged to 198.51.100.66. A header is trustworthy only
  if, on BOTH requests, it is present and EVERY value of it equals your real IP, and the forged sentinel appears
  in none of its values. Your public IP is passed in; the probe calls no third-party service.

The server holds no secrets, and the probe Sprite must not hold any either.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

FORGED = "198.51.100.66"
CANDIDATES = ("X-Forwarded-For", "X-Real-IP", "Fly-Client-IP", "CF-Connecting-IP", "True-Client-IP",
              "X-Client-IP", "X-Sprite-Client-IP", "X-Envoy-External-Address")


class Echo(BaseHTTPRequestHandler):
    def log_message(self, *a: Any) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802
        pairs = [[k, v] for k, v in self.headers.raw_items()]  # ordered, duplicates kept
        body = json.dumps({"peer": self.client_address[0], "headers": pairs}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _CountingServer(HTTPServer):
    def __init__(self, *a: Any, **k: Any) -> None:
        super().__init__(*a, **k)
        self.served = 0

    def finish_request(self, request: Any, client_address: Any) -> None:
        super().finish_request(request, client_address)
        self.served += 1


def serve_bounded(port: int = 8080, max_requests: int = 2, deadline_s: float = 60.0, host: str = "0.0.0.0",
                  ready: Any = None) -> int:
    """Answer at most `max_requests` requests, exit at `deadline_s` regardless. No serve_forever."""
    srv = _CountingServer((host, port), Echo)
    srv.timeout = 0.5
    if ready is not None:
        ready(srv.server_address[1])
    end = time.monotonic() + deadline_s
    try:
        while srv.served < max_requests and time.monotonic() < end:
            srv.handle_request()
    finally:
        srv.server_close()
    return 0


def values_by_header(pairs: list[list[str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for k, v in pairs:
        out.setdefault(str(k).lower(), []).append(str(v).strip())
    return out


def verdicts(plain: list[list[str]], forged: list[list[str]], my_ip: str) -> dict[str, Any]:
    p, f = values_by_header(plain), values_by_header(forged)
    out: dict[str, Any] = {}
    for h in sorted(set(p) | set(f)):
        pv, fv = p.get(h, []), f.get(h, [])
        if not any(my_ip in v or FORGED in v for v in pv + fv):
            continue  # unrelated header
        trusted = bool(pv) and bool(fv) and all(v == my_ip for v in pv + fv) and not any(FORGED in v for v in fv)
        out[h] = {"plain": pv, "forged": fv, "trustworthy": trusted}
    return out


def client(url: str, my_ip: str) -> int:
    def get(extra: list[tuple[str, str]]) -> list[list[str]]:
        req = urllib.request.Request(url.rstrip("/") + "/")
        for k, v in extra:
            req.add_header(k, v)
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())["headers"]

    plain = get([])
    forged = get([(h, FORGED) for h in CANDIDATES] + [("Forwarded", f"for={FORGED}")])
    v = verdicts(plain, forged, my_ip)
    trust = [h for h, x in v.items() if x["trustworthy"]]
    print(json.dumps({"your_ip": my_ip, "candidates": v, "trust": trust or None}, indent=2))
    return 0


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[0] == "--client":
        return client(argv[1], argv[2])
    if argv and argv[0] == "--serve":
        args = dict(zip(argv[1::2], argv[2::2]))
        return serve_bounded(max_requests=int(args.get("--max-requests", 2)),
                             deadline_s=float(args.get("--deadline", 60)))
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
