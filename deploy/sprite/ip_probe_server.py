#!/usr/bin/env python3
"""H1 (#189) client-IP probe: which proxy header, if any, can be trusted for the client IP?

Run INSIDE the throwaway Sprite `srdtest-dryrun` as its HTTP service on port 8080, then send requests from OUTSIDE
with forged headers:

    # inside the Sprite (temporary; delete the service afterwards)
    sprite-env services create ipprobe --cmd python3 --args /path/to/ip_probe_server.py --http-port 8080
    # outside: make the URL public for the probe only, then
    python3 ip_probe_server.py --client https://srdtest-dryrun-<org>.sprites.app <your-public-ip>

(Look up your public IP yourself, e.g. from your router or ISP. The probe calls no third-party service.)

`--client` sends the same request twice, once plain and once with every candidate header forged to 198.51.100.66,
and prints what arrived. A header is trustworthy only if it is present on the plain request, carries the caller's
real public IP, and still carries that IP (not 198.51.100.66, and not a chain containing it) on the forged request.
The verdict is printed. Put that header name in gateway.json `client_ip_header`, or leave it unset if none qualifies.

The server echoes request headers only. It holds no secrets, and the probe Sprite must not hold any either.
"""

from __future__ import annotations

import json
import sys
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FORGED = "198.51.100.66"
CANDIDATES = ("X-Forwarded-For", "X-Real-IP", "Fly-Client-IP", "CF-Connecting-IP", "True-Client-IP",
              "X-Client-IP", "Forwarded", "X-Sprite-Client-IP", "X-Envoy-External-Address")


class Echo(BaseHTTPRequestHandler):
    def log_message(self, *a):
        return

    def do_GET(self):
        body = json.dumps({"peer": self.client_address[0], "headers": dict(self.headers.items())}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def client(url: str, my_ip: str) -> int:
    def get(extra: dict[str, str]) -> dict:
        req = urllib.request.Request(url.rstrip("/") + "/", headers=extra)
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())

    plain = {k.lower(): v for k, v in get({})["headers"].items()}
    forged = {k.lower(): v for k, v in get({h: FORGED for h in CANDIDATES if h != "Forwarded"}
                                         | {"Forwarded": f"for={FORGED}"})["headers"].items()}
    verdicts = {}
    for h in sorted({*plain, *forged}):
        p, f = plain.get(h, ""), forged.get(h, "")
        if my_ip not in p and FORGED not in f:
            continue
        trusted = p.strip() == my_ip and f.strip() == my_ip
        verdicts[h] = {"plain": p, "forged": f, "trustworthy": trusted}
    print(json.dumps({"your_ip": my_ip, "candidates": verdicts,
                      "trust": [h for h, v in verdicts.items() if v["trustworthy"]] or None}, indent=2))
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--client":
        raise SystemExit(client(sys.argv[2], sys.argv[3]))
    ThreadingHTTPServer(("0.0.0.0", 8080), Echo).serve_forever()
