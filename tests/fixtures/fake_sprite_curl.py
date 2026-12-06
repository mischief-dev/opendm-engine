#!/usr/bin/env python3
"""Fake `sprite` and `curl` for tests/test_gateway_drill.py (#188). It makes no network calls.

Installed on PATH under both names; argv[0] picks the role. State lives in $FAKE_STATE (JSON), and every call
is appended to $FAKE_LOG. Knobs (env):
- FAKE_FAIL_GET_AFTER_KILL=1: the read-back GET right after the kill PUT fails (curl exit 22).
- FAKE_CHILDREN: the answer to the children probe ("" means the exec fails).
- FAKE_ANON: the anonymous URL status for a request with Accept: application/json (default 401).
- FAKE_ANON_PLAIN, FAKE_ANON_LOCATION, FAKE_ANON_BODY: the answer to a plain anonymous request (no JSON Accept).
  The default is what the real Sprites proxy sends (#211): 302 to https://sprites.dev/auth/sprite?return_url=..., with a small login
  body. -o and -w '%{http_code} %{redirect_url}' are honoured.
- FAKE_MODEL: the provider's status for an allowed model call (default 400: empty contents).
- FAKE_EXACT_BLOCK_BROKEN=1: exact-path block entries don't match (to prove the drill catches it). An allowed
  GET /v1beta/models then answers FAKE_MODEL like any allowed call.
- FAKE_SLEEP: seconds each call takes (so a test can signal the drill mid-run).
- FAKE_TERM_AFTER_KILL_PUT=1: right after the kill PUT, send SIGTERM to the calling drill script.
- FAKE_READBACK_ALLOW_ALL: by default the read-back GET omits allow_all when it's false, like the real Sprites API
  (#209). "true" reports allow_all true; "string-false" reports the string "false".
"""

import json
import os
import sys
from pathlib import Path

STATE = Path(os.environ["FAKE_STATE"])
LOG = Path(os.environ["FAKE_LOG"])
KILL_PREFIX = "srd-killed-nomatch"
# The Sprites' labels, as `sprite create --label` would have set them.
LABELS = {"srd-playtest-live": ["srd-key=gemini-live"], "srdtest-dryrun": [],
          # CoS 5831: the live pool (org opendm-demo)
          **{f"srd-playtest-live-0{i}": ["srd-key=gemini-live"] for i in (1, 2, 3)}}


def _match(pattern: str, path: str, *, block: bool = False) -> bool:
    if pattern.endswith("*"):
        return path.startswith(pattern[:-1])
    if block and os.environ.get("FAKE_EXACT_BLOCK_BROKEN"):
        return False  # exact block entries silently don't match
    return path == pattern


def connector_status(policy: dict | None, sprite: str, path: str) -> str:
    """The connector gateway's answer, modelled on the H1 probe: selectors, then block-beats-allow, query ignored."""
    p = policy or {}
    if not p.get("allow_all"):
        prefix_ok = bool(p.get("name_prefix")) and sprite.startswith(p["name_prefix"])
        labels_ok = set(p.get("sprite_labels") or []) <= set(LABELS.get(sprite, []))
        if not (prefix_ok and labels_ok):
            return "403"
    path = path.split("?", 1)[0]
    if any(_match(b, path, block=True) for b in p.get("blocked_endpoints") or []):
        return "403"
    if not any(_match(a, path) for a in p.get("allowed_endpoints") or []):
        return "403"
    return os.environ.get("FAKE_MODEL", "400")


def load() -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text())
    # The live connector starts on the reviewed live policy ($FAKE_INITIAL_POLICY), as it would in production.
    initial = os.environ.get("FAKE_INITIAL_POLICY")
    policy = json.loads(Path(initial).read_text())["access_policy"] if initial else None
    return {"policy": policy, "killed": False, "ever_killed": False}


def save(st: dict) -> None:
    STATE.write_text(json.dumps(st))


def log(role: str, argv: list[str]) -> None:
    with LOG.open("a") as fh:
        fh.write(role + " " + " ".join(argv) + "\n")


def curl(argv: list[str]) -> int:
    st = load()
    method, data, cfg, url = "GET", None, None, None
    headers: list[str] = []
    out_file, wfmt = None, "%{http_code}"
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-X",):
            method = argv[i + 1]; i += 2; continue
        if a == "--data":
            data = argv[i + 1]; i += 2; continue
        if a in ("--config", "-K"):
            cfg = argv[i + 1]; i += 2; continue
        if a == "-H":
            headers.append(argv[i + 1].lower()); i += 2; continue
        if a == "-o":
            out_file = argv[i + 1]; i += 2; continue
        if a == "-w":
            wfmt = argv[i + 1]; i += 2; continue
        if a in ("--max-time",):
            i += 2; continue
        if not a.startswith("-"):
            url = a
        i += 1
    if url and url.startswith("https://api.sprites.dev/v1/oauth/connections/"):
        token = os.environ.get("SPRITES_TOKEN", "")
        if not cfg or token not in Path(cfg).read_text():
            return 22
        if (os.stat(cfg).st_mode & 0o077) != 0:
            return 22  # the auth file must be 0600
        if method == "PUT":
            policy = json.loads(Path(data[1:]).read_text())["access_policy"]
            st["policy"] = policy
            if os.environ.get("FAKE_FAIL_GET_AFTER_KILL") and policy.get("name_prefix") == KILL_PREFIX:
                st["fail_next_get"] = True
            save(st)
            print("{}")
            if os.environ.pop("FAKE_TERM_AFTER_KILL_PUT", None) and policy.get("name_prefix") == KILL_PREFIX:
                import signal

                os.kill(os.getppid(), signal.SIGTERM)
            return 0
        if st.pop("fail_next_get", False):
            save(st)
            return 22
        readback = dict(st["policy"] or {})
        # The real Sprites API omits allow_all from the read-back when it's false (#209).
        knob = os.environ.get("FAKE_READBACK_ALLOW_ALL", "")
        if knob == "true":
            readback["allow_all"] = True
        elif knob == "string-false":
            readback["allow_all"] = "false"
        elif readback.get("allow_all") is False:
            del readback["allow_all"]
        print(json.dumps({"connection": {"id": "DeaSns9CUT6lucCL8NRz1w", "provider": "gemini", "access_policy": readback}}))
        return 0
    if url and ".sprites.app" in url:
        if "accept: application/json" in headers:
            code, location, body = os.environ.get("FAKE_ANON", "401"), "", '{"error":"unauthorized"}'
        else:
            code = os.environ.get("FAKE_ANON_PLAIN", "302")
            location = os.environ.get("FAKE_ANON_LOCATION", "https://sprites.dev/auth/sprite?return_url=" + url)
            body = os.environ.get("FAKE_ANON_BODY", '<html><a href="https://sprites.dev/auth/sprite">Sign in</a></html>')
        if out_file and out_file != "/dev/null":
            Path(out_file).write_text(body)
        print(wfmt.replace("%{http_code}", code).replace("%{redirect_url}", location if code.startswith("3") else ""),
              end="")
        return 0
    print("000", end="")
    return 7


def sprite(argv: list[str]) -> int:
    st = load()
    if argv and argv[0] == "info":
        print("URL: https://srd-playtest-live-abc123.sprites.app")
        return 0
    if argv[:2] == ["config", "update"]:
        return 0
    if argv and argv[0] == "exec":
        cmd = argv[argv.index("--") + 1:]
        joined = " ".join(cmd)
        if "kill" in cmd and "on" in cmd:
            st["killed"] = st["ever_killed"] = True
            save(st)
            return 0
        if "kill" in cmd and "off" in cmd:
            st["killed"] = False
            save(st)
            return 0
        if cmd[0] == "curl" and "127.0.0.1" in joined:
            print("503" if st["killed"] else "200", end="")
            return 0
        if cmd[0] == "curl" and "/v1/gateway/" in joined:
            sprite_name = argv[argv.index("-s") + 1]
            url = [a for a in cmd if a.startswith("https://api.sprites.dev/v1/gateway/")][0]
            path = "/" + url.split("/v1/gateway/gemini/", 1)[1].split("/", 1)[1]
            print(connector_status(st["policy"], sprite_name, path), end="")
            return 0
        if "pgrep" in joined:
            ans = os.environ.get("FAKE_CHILDREN", "gone" if st["killed"] else "alive")
            if ans == "":
                return 1
            print(ans)
            return 0
        if "KILL" in joined:
            print("present" if st["killed"] else "gone")
            return 0
        if "grep" in cmd and "-c" in cmd:
            print("1" if st["ever_killed"] else "0")
            return 0
    return 1


def main() -> int:
    if os.environ.get("FAKE_SLEEP"):
        import time

        time.sleep(float(os.environ["FAKE_SLEEP"]))
    role = Path(sys.argv[0]).name
    log(role, sys.argv[1:])
    return curl(sys.argv[1:]) if role == "curl" else sprite(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
