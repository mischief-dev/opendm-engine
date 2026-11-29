#!/usr/bin/env python3
"""H1 (#189) probe driver: policy phases on the PROBE connector, then teardown. Run by Infra Ops on the operator
machine (it uses the `sprite` CLI and its login), after Patrick OKs the probe spend.

    python3 deploy/sprite/probe_policy.py --org <org> --connection-id <id> \\
        --gateway https://api.sprites.dev/v1/gateway/<slug>/<id> [--sprite srdtest-dryrun] \\
        [--other-sprite srdprobe-other] [--put-form plain|custom_api] [--out probe-report.json]

Guarantees (CTO MF3):
- It refuses to touch any connector that isn't the probe connector, checked with a GET before anything else: the id
  passed on the command line, provider `gemini`, and a current policy already scoped to `srdtest-dryrun` (only:
  the deny-all prefix is also the kill policy, so a killed live connector must never pass). Provider connectors
  have no name. The live connector (prefix `srd-playtest-live`) can't pass.
- Every PUT is the FULL access_policy object: `allow_all: false`, `name_prefix: srdtest-dryrun`, and both endpoint
  lists. A partial PUT would replace the policy and could open the key to every Sprite.
- After each PUT it GETs the policy back and diffs it BEFORE any traffic. Any difference (e.g. endpoint lists
  dropped on a provider connector) stops the probe.
- Phases: native allowlist, compat-only allowlist, then the same path on both lists (block must win). The
  non-matching Sprite runs --expect-denied during the native phase.
- Responses may come wrapped as {"connection": {...}} or bare; both are read the same way.
- `finally`, whatever happened: PUT the deny-all policy, DELETE only this probe connector, destroy only the two named
  throwaway Sprites, then GET the connector and FAIL unless it's 404.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from probe_connector import PROBE_PREFIX, phases  # noqa: E402

# Provider connectors have no name (#189 r4): the probe connector is identified by the connection id the operator
# passes, its provider, and a current policy that already scopes it to the probe prefix (never the deny-all one).
PROBE_PROVIDER = "gemini"
DENY_ALL = {"allow_all": False, "name_prefix": "srd-killed-nomatch", "sprite_labels": ["srd-killed=nomatch"],
            "blocked_endpoints": ["/*"]}
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SPRITE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

Runner = Callable[[list[str], str | None], tuple[int, str]]


def run_cmd(argv: list[str], stdin: str | None = None) -> tuple[int, str]:
    p = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=300)
    return p.returncode, p.stdout


class ProbeError(RuntimeError):
    pass


class Probe:
    def __init__(self, *, org: str, connection_id: str, gateway: str, sprite: str, other_sprite: str,
                 put_form: str = "plain", runner: Runner = run_cmd, sprite_bin: str = "sprite") -> None:
        if not _ID_RE.match(connection_id):
            raise ProbeError("bad connection id")
        if not gateway.startswith("https://api.sprites.dev/v1/gateway/") or not gateway.rstrip("/").endswith(
                "/" + connection_id):
            raise ProbeError("--gateway must be https://api.sprites.dev/v1/gateway/<slug>/<connection-id>")
        if not (_SPRITE_RE.match(sprite) and sprite.startswith(PROBE_PREFIX)):
            raise ProbeError(f"--sprite must be a throwaway inside the {PROBE_PREFIX!r} prefix")
        if not _SPRITE_RE.match(other_sprite) or other_sprite.startswith(PROBE_PREFIX):
            raise ProbeError(f"--other-sprite must be a throwaway OUTSIDE the {PROBE_PREFIX!r} prefix")
        if other_sprite.startswith("srd-playtest-live"):
            raise ProbeError("refusing to use the live Sprite")
        self.org, self.cid, self.gateway = org, connection_id, gateway.rstrip("/")
        self.sprite, self.other = sprite, other_sprite
        self.put_path = (f"/v1/oauth/connections/custom_api/{connection_id}" if put_form == "custom_api"
                         else f"/v1/oauth/connections/{connection_id}")
        self.get_path = f"/v1/oauth/connections/{connection_id}"
        self.run, self.bin = runner, sprite_bin
        self.report: dict[str, Any] = {"connection_id": connection_id, "sprite": sprite, "other_sprite": other_sprite,
                                       "put_path": self.put_path, "phases": [], "teardown": {}}

    # ---- platform calls (all through the sprite CLI)

    def api(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
        argv = [self.bin, "api", "-o", self.org, path, "--", "-sS", "-X", method, "-w", "\n%{http_code}"]
        stdin = None
        if body is not None:
            argv += ["-H", "Content-Type: application/json", "--data-binary", "@-"]
            stdin = json.dumps(body)
        rc, out = self.run(argv, stdin)
        text, _, code = out.rpartition("\n")
        try:
            status = int(code.strip())
        except ValueError as exc:
            raise ProbeError(f"sprite api {method} {path}: no status (rc={rc})") from exc
        try:
            data = json.loads(text) if text.strip() else None
        except ValueError:
            data = text[:200]
        return status, data

    def exec_probe(self, sprite: str, phase: str, expect_denied: bool) -> dict[str, Any]:
        argv = [self.bin, "exec", "-o", self.org, "-s", sprite, "--no-stdin",
                "--file", f"{HERE / 'probe_connector.py'}:/tmp/probe_connector.py", "--",
                "python3", "/tmp/probe_connector.py", "--gateway", self.gateway, "--phase", phase]
        if expect_denied:
            argv.append("--expect-denied")
        rc, out = self.run(argv, None)
        try:
            res = json.loads(out)
        except ValueError:
            res = None
        if not isinstance(res, dict):
            res = {"error": "unparseable probe output"}
        res["rc"] = rc
        return res

    @staticmethod
    def side_failures(res: Any) -> list[str]:
        """A probe that crashed, printed nothing or no failures list is a FAILED case, never a pass (#189 r3 MF2)."""
        if not isinstance(res, dict):
            return ["probe_error:no_result"]
        out: list[str] = []
        if "refused" in res:
            out.append("refused")
        fails = res.get("failures")
        if not isinstance(fails, list):
            out.append("probe_error:" + (res.get("error") or "missing_failures_list").replace(" ", "_"))
        else:
            out += [str(f) for f in fails]
        if res.get("rc") != 0:
            out.append(f"probe_error:rc={res.get('rc')}")
        return out

    # ---- policy

    def full_policy(self, phase: str) -> dict[str, Any]:
        p = phases()[phase]
        return {"allow_all": False, "name_prefix": PROBE_PREFIX, "allowed_endpoints": list(p["allowed"]),
                "blocked_endpoints": list(p["blocked"])}

    @staticmethod
    def _norm(policy: Any) -> Any:
        if not isinstance(policy, dict):
            return policy
        out = {k: v for k, v in policy.items() if v not in (None, [], "")}
        for k in ("allowed_endpoints", "blocked_endpoints", "sprite_labels"):
            if isinstance(out.get(k), list):
                out[k] = sorted(out[k])
        return out

    @staticmethod
    def unwrap(data: Any) -> Any:
        """GET /v1/oauth/connections/<id> answers {"connection": {...}} (Infra Ops, #189 run 1). Accept the wrapped
        and the bare shape alike, for GET and PUT responses."""
        if isinstance(data, dict) and isinstance(data.get("connection"), dict):
            return data["connection"]
        return data

    def put_and_verify(self, policy: dict[str, Any]) -> None:
        status, _ = self.api("PUT", self.put_path, {"access_policy": policy})
        if not 200 <= status < 300:
            raise ProbeError(f"policy PUT returned {status}")
        status, data = self.api("GET", self.get_path)
        conn = self.unwrap(data)
        got = conn.get("access_policy") if isinstance(conn, dict) else None
        if status != 200 or self._norm(got) != self._norm(policy):
            raise ProbeError(f"policy read-back differs from what was PUT: sent {self._norm(policy)}, "
                             f"got {self._norm(got)}")

    # ---- the run

    def check_connector(self) -> None:
        """Refuse unless this is the probe connector: the id the operator named, provider gemini, and a current policy
        already scoped to the probe prefix. The live connector never passes, killed (deny-all prefix) or not."""
        status, data = self.api("GET", self.get_path)
        conn = self.unwrap(data)
        if status != 200 or not isinstance(conn, dict):
            raise ProbeError(f"refusing: GET connector {self.cid} answered HTTP {status}; nothing was changed")
        cid, provider = conn.get("id"), conn.get("provider")
        pol = conn.get("access_policy") if isinstance(conn.get("access_policy"), dict) else {}
        prefix = pol.get("name_prefix")
        problems = []
        if cid != self.cid:
            problems.append(f"id is {cid!r}")
        if provider != PROBE_PROVIDER:
            problems.append(f"provider is {provider!r}")
        # #203 MF5: srdtest-dryrun ONLY. The deny-all prefix is also the kill policy, so a killed LIVE connector
        # would otherwise pass this check and get repolicied and DELETEd.
        if prefix != PROBE_PREFIX or pol.get("allow_all"):
            problems.append(f"its current policy isn't probe-scoped (name_prefix {prefix!r}, "
                            f"allow_all {pol.get('allow_all')!r})")
        if problems:
            raise ProbeError(f"refusing: connector {self.cid} doesn't look like the probe connector ("
                             + "; ".join(problems) + "); nothing was changed")

    def phases_run(self) -> None:
        for phase in ("native", "compat", "blockwins"):
            entry: dict[str, Any] = {"phase": phase, "policy": self.full_policy(phase)}
            self.report["phases"].append(entry)
            self.put_and_verify(entry["policy"])
            entry["accepted"] = True
            entry["inside"] = self.exec_probe(self.sprite, phase, expect_denied=False)
            if phase == "native":
                entry["outside"] = self.exec_probe(self.other, phase, expect_denied=True)

    def teardown(self) -> None:
        t = self.report["teardown"]
        try:
            st, _ = self.api("PUT", self.put_path, {"access_policy": DENY_ALL})
            t["deny_all_put"] = st
        except ProbeError as exc:
            t["deny_all_put"] = str(exc)
        try:
            st, _ = self.api("DELETE", self.get_path)
            t["connector_delete"] = st
        except ProbeError as exc:
            t["connector_delete"] = str(exc)
        for name in (self.sprite, self.other):
            rc, _ = self.run([self.bin, "destroy", "--force", "-o", self.org, "-s", name], None)
            t[f"destroy_{name}"] = rc
        st, _ = self.api("GET", self.get_path)
        t["connector_get_after"] = st
        if st != 404:
            raise ProbeError(f"TEARDOWN FAILED: connector {self.cid} still answers {st} (want 404). Delete it now.")

    def go(self) -> dict[str, Any]:
        self.check_connector()  # before the try: a wrong connector is never touched, not even by the teardown
        failure: str | None = None
        try:
            self.phases_run()
        except ProbeError as exc:
            failure = str(exc)
        finally:
            self.teardown()
        self.report["failure"] = failure
        fails: list[str] = []
        for p in self.report["phases"]:
            sides = ("inside", "outside") if p["phase"] == "native" else ("inside",)
            for side in sides:
                if p.get("accepted") or side in p:  # a phase whose policy was accepted must have run its probes
                    fails += [f"{p['phase']}:{side}:{c}" for c in self.side_failures(p.get(side))]
        self.report["case_failures"] = fails
        return self.report


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--org", required=True)
    ap.add_argument("--connection-id", required=True)
    ap.add_argument("--gateway", required=True)
    ap.add_argument("--sprite", default="srdtest-dryrun")
    ap.add_argument("--other-sprite", default="srdprobe-other")
    ap.add_argument("--put-form", choices=["plain", "custom_api"], default="plain")
    ap.add_argument("--out", default="probe-report.json")
    a = ap.parse_args(argv)
    try:
        probe = Probe(org=a.org, connection_id=a.connection_id, gateway=a.gateway, sprite=a.sprite,
                      other_sprite=a.other_sprite, put_form=a.put_form, runner=run_cmd)
        report = probe.go()
    except ProbeError as exc:
        print(f"probe: {exc}", file=sys.stderr)
        return 1
    fd = os.open(a.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(report, fh, indent=2)
    print(json.dumps({"failure": report["failure"], "case_failures": report["case_failures"],
                      "teardown": report["teardown"]}, indent=2))
    return 1 if report["failure"] or report["case_failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
