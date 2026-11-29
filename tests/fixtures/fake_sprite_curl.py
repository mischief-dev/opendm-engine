#!/usr/bin/env python3
"""Fake `sprite` and `curl` for tests/test_gateway_drill.py (#188). It makes no network calls.

Installed on PATH under both names; argv[0] picks the role. State lives in $FAKE_STATE (JSON), and every call
is appended to $FAKE_LOG. Knobs (env):
- FAKE_FAIL_GET_AFTER_KILL=1: the read-back GET right after the kill PUT fails (curl exit 22).
- FAKE_CHILDREN: the answer to the children probe ("" means the exec fails).
- FAKE_ANON: the anonymous URL status (default 401).
- FAKE_MODEL: the model status when the connector is live (default 400).
- FAKE_SLEEP: seconds each call takes (so a test can signal the drill mid-run).
- FAKE_TERM_AFTER_KILL_PUT=1: right after the kill PUT, send SIGTERM to the calling drill script.
"""

import json
import os
import sys
from pathlib import Path

STATE = Path(os.environ["FAKE_STATE"])
LOG = Path(os.environ["FAKE_LOG"])
KILL_PREFIX = "srd-killed-nomatch"


def load() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {"policy": None, "killed": False, "ever_killed": False}


def save(st: dict) -> None:
    STATE.write_text(json.dumps(st))


def log(role: str, argv: list[str]) -> None:
    with LOG.open("a") as fh:
        fh.write(role + " " + " ".join(argv) + "\n")


def curl(argv: list[str]) -> int:
    st = load()
    method, data, cfg, url = "GET", None, None, None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-X",):
            method = argv[i + 1]; i += 2; continue
        if a == "--data":
            data = argv[i + 1]; i += 2; continue
        if a in ("--config", "-K"):
            cfg = argv[i + 1]; i += 2; continue
        if a in ("-o", "-w", "--max-time", "-H"):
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
        print(json.dumps({"id": "conn_abc123", "access_policy": st["policy"] or {}}))
        return 0
    if url and ".sprites.app" in url:
        print(os.environ.get("FAKE_ANON", "401"), end="")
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
            killed = (st["policy"] or {}).get("name_prefix") == KILL_PREFIX
            print("403" if killed else os.environ.get("FAKE_MODEL", "400"), end="")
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
