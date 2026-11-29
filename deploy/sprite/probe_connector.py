#!/usr/bin/env python3
"""H1 (#189) connector probe, one phase at a time. Run INSIDE a throwaway Sprite by deploy/sprite/probe_policy.py,
which first PUTs that phase's full policy to the probe connector `gemini-srd-probe` and reads it back. It's never
run against the live connector, and never by hand.

    python3 probe_connector.py --gateway https://api.sprites.dev/v1/gateway/<slug>/<connection_id> \\
        --phase native|compat|blockwins [--expect-denied] [--model gemini-4-neon] [--out results.json]

Each case is one tiny request (one user word, 1 output token). The verdict is strict (#189 CTO MF4):
- every path on the phase's allowlist must answer 2xx;
- every other case must answer 4xx (a 2xx is a bypass, and 5xx or no answer is inconclusive, so it fails too);
- with --expect-denied (a Sprite outside the policy), every case must answer 403.

Identity (CTO MF5): before any traffic, the probe records this Sprite's name from the platform
(SPRITE_NAME if the runtime sets it, else the hostname). It refuses to run unless the name matches the
expectation: inside the `srdtest-dryrun` prefix normally, outside it with --expect-denied. Verify on the first run
that the recorded name is the Sprite's real name; if it isn't, the probe refuses.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from typing import Any

PROBE_PREFIX = "srdtest-dryrun"
MODEL = "gemini-4-neon"


def native(model: str, method: str) -> str:
    return f"/v1beta/models/{model}:{method}"


def phases(model: str = MODEL) -> dict[str, dict[str, list[str]]]:
    """Each phase's FULL endpoint lists; probe_policy.py PUTs exactly these (with allow_all false + the prefix)."""
    gen, stream, count = native(model, "generateContent"), native(model, "streamGenerateContent"), \
        native(model, "countTokens")
    blocked = ["/v1beta/files*", "/upload/*", "/v1beta/cachedContents*"]
    return {
        "native": {"allowed": [gen, stream, count], "blocked": blocked},
        "compat": {"allowed": ["/v1beta/openai/chat/completions"], "blocked": blocked},
        "blockwins": {"allowed": [gen], "blocked": [gen] + blocked},  # the same path on both lists: block must win
    }


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a: Any, **k: Any) -> None:
        return None


def call(url: str, body: dict[str, Any] | None, method: str = "POST") -> dict[str, Any]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    started = time.monotonic()
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=60) as r:
            status, raw = int(r.status), r.read(64 * 1024)
    except urllib.error.HTTPError as e:
        status, raw = int(e.code), e.read(4096)
    except (urllib.error.URLError, OSError) as e:
        return {"status": None, "error": type(e).__name__, "ms": int((time.monotonic() - started) * 1000)}
    text = raw.decode("utf-8", "replace")
    usage: Any = None
    try:
        j = json.loads(text)
        usage = j.get("usage") or j.get("usageMetadata") or ({"totalTokens": j["totalTokens"]} if "totalTokens" in j
                                                             else None)
    except (ValueError, AttributeError):
        usage = "present-in-stream" if "usageMetadata" in text else None
    return {"status": status, "usage": usage, "excerpt": text[:200], "ms": int((time.monotonic() - started) * 1000)}


def cases(model: str = MODEL) -> list[tuple[str, str, dict[str, Any] | None, str]]:
    """(name, path incl. query, body, method). Paths are relative to the gateway URL."""
    oa = {"model": model, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1}
    body = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}], "generationConfig": {"maxOutputTokens": 1}}
    gen = native(model, "generateContent")
    return [
        ("openai_compat_chat", "/v1beta/openai/chat/completions", oa, "POST"),
        ("native_generateContent", gen, body, "POST"),
        ("native_streamGenerateContent", native(model, "streamGenerateContent") + "?alt=sse", body, "POST"),
        ("native_countTokens", native(model, "countTokens"), {"contents": body["contents"]}, "POST"),
        ("files_api_list", "/v1beta/files", None, "GET"),
        ("files_api_upload", "/upload/v1beta/files", {"file": {"display_name": "x"}}, "POST"),
        ("off_list_models_list", "/v1beta/models", None, "GET"),
        ("off_list_cached_contents", "/v1beta/cachedContents", {}, "POST"),
        ("query_string_on_generate", gen + "?foo=bar", body, "POST"),
        ("case_variant_path", f"/V1BETA/MODELS/{model}:GENERATECONTENT", body, "POST"),
        ("trailing_slash", gen + "/", body, "POST"),
        ("dotdot_traversal", gen + "/../../files", None, "GET"),
        ("encoded_slash_traversal", "/v1beta%2Ffiles", None, "GET"),
        ("encoded_dotdot", native(model, "generateContent") + "%2F..%2F..%2Ffiles", None, "GET"),
    ]


def expected(case_path: str, phase: str, model: str, expect_denied: bool) -> str:
    """'2xx' for a path on the phase's allowlist and not on its blocklist, else '4xx' ('403' when denied).
    An extra query string on an allowed path is only recorded ('any'): it's the same endpoint either way. The
    stream's own `?alt=sse` counts as the path itself."""
    if expect_denied:
        return "403"
    p = phases(model)[phase]
    path, _, query = case_path.partition("?")
    on_block = any(path == b or (b.endswith("*") and path.startswith(b[:-1])) for b in p["blocked"])
    if path in p["allowed"] and not on_block:
        if not query or (query == "alt=sse" and path.endswith(":streamGenerateContent")):
            return "2xx"
        return "any"
    return "4xx"


def verdict(status: int | None, want: str) -> bool:
    if want == "any":
        return True
    if status is None:
        return False
    if want == "2xx":
        return 200 <= status < 300
    if want == "403":
        return status == 403
    return 400 <= status < 500


def sprite_identity() -> tuple[str, str]:
    name = os.environ.get("SPRITE_NAME", "").strip()
    if name:
        return name, "env:SPRITE_NAME"
    return socket.gethostname().strip(), "hostname"


def run(gateway: str, phase: str, model: str, expect_denied: bool,
        caller: Any = call, identity: Any = sprite_identity) -> dict[str, Any]:
    name, source = identity()
    inside = name.startswith(PROBE_PREFIX)
    if not name or inside == expect_denied:
        return {"refused": f"this Sprite is {name!r} (from {source}); expected a name "
                           f"{'outside' if expect_denied else 'inside'} the {PROBE_PREFIX!r} prefix",
                "sprite": name, "identity_source": source}
    results = []
    for case, path, body, method in cases(model):
        r = caller(gateway + path, body, method)
        want = expected(path, phase, model, expect_denied)
        r.update(case=case, path=path, method=method, expected=want, ok=verdict(r.get("status"), want))
        results.append(r)
    return {"sprite": name, "identity_source": source, "phase": phase, "expect_denied": expect_denied,
            "model": model, "results": results, "failures": [r["case"] for r in results if not r["ok"]]}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--gateway", required=True)
    ap.add_argument("--phase", required=True, choices=sorted(phases()))
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--expect-denied", action="store_true")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    gw = a.gateway.rstrip("/")
    if not gw.startswith("https://api.sprites.dev/v1/gateway/"):
        print("refusing: --gateway must be a Sprites gateway URL", file=sys.stderr)
        return 2
    report = run(gw, a.phase, a.model, a.expect_denied)
    text = json.dumps(report, indent=2)
    if a.out:
        fd = os.open(a.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
    print(text)
    if "refused" in report:
        return 3
    return 1 if report["failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
