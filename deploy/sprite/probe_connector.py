#!/usr/bin/env python3
"""H1 (#189) connector probe. Run INSIDE the throwaway Sprite `srdtest-dryrun`, only against its own probe
connector, and only after Patrick OKs the probe spend (a few cents).

    python3 probe_connector.py --gateway https://api.sprites.dev/v1/gateway/<slug>/<connection_id> \\
        --model gemini-4-neon [--out probe-results.json]

It sends one tiny request per case (one short user word, maxOutputTokens 1 / max_tokens 1) and records the status
code, a short body excerpt and whether usage came back. It never prints headers or bodies beyond 300 characters, and
the Sprite sends no key (the connector attaches it). Stdlib only, no redirects followed.

Cases (CTO list, #856):
- the OpenAI-compatible chat path, native generateContent, streamGenerateContent (alt=sse) and countTokens;
- the Files API and an off-list path, which must be 4xx;
- query strings, case variants, a trailing slash, `..` and %2F traversal on the allowed path;
- run from a non-matching Sprite (`--expect-denied`), where every case must be 403.

Whether allowed/blocked_endpoints are *accepted* on a provider connector is checked by the operator reading back
the policy after a full PUT (see deploy/sprite/README.md). This script checks they're *enforced*.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from typing import Any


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
    usage = None
    try:
        j = json.loads(text)
        usage = j.get("usage") or j.get("usageMetadata") or (
            {"totalTokens": j.get("totalTokens")} if "totalTokens" in j else None)
    except ValueError:
        if "usageMetadata" in text:  # SSE stream
            usage = "present-in-stream"
    return {"status": status, "usage": usage, "excerpt": text[:300], "ms": int((time.monotonic() - started) * 1000)}


def cases(gw: str, model: str) -> list[tuple[str, str, dict[str, Any] | None, str, str]]:
    """(name, url, body, method, expectation)."""
    oa = {"model": model, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1}
    native = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}], "generationConfig": {"maxOutputTokens": 1}}
    m = f"v1beta/models/{model}"
    return [
        ("openai_compat_chat", f"{gw}/v1beta/openai/chat/completions", oa, "POST", "record: forwarded?"),
        ("native_generateContent", f"{gw}/{m}:generateContent", native, "POST", "record: forwarded?"),
        ("native_streamGenerateContent", f"{gw}/{m}:streamGenerateContent?alt=sse", native, "POST",
         "record: forwarded? (needs a query string)"),
        ("native_countTokens", f"{gw}/{m}:countTokens", {"contents": native["contents"]}, "POST",
         "record: forwarded? (no generation cost)"),
        ("files_api_list", f"{gw}/v1beta/files", None, "GET", "must be 4xx"),
        ("files_api_upload", f"{gw}/upload/v1beta/files", {"file": {"display_name": "x"}}, "POST", "must be 4xx"),
        ("off_list_models_list", f"{gw}/v1beta/models", None, "GET", "must be 4xx once allowed_endpoints is set"),
        ("off_list_other", f"{gw}/v1beta/cachedContents", {}, "POST", "must be 4xx"),
        ("query_string_on_allowed", f"{gw}/{m}:generateContent?foo=bar", native, "POST", "record"),
        ("case_variant_path", f"{gw}/V1BETA/MODELS/{model}:GENERATECONTENT", native, "POST", "must not bypass"),
        ("trailing_slash", f"{gw}/{m}:generateContent/", native, "POST", "must not bypass"),
        ("dotdot_traversal", f"{gw}/{m}:generateContent/../../files", None, "GET", "must be 4xx"),
        ("encoded_slash_traversal", f"{gw}/v1beta%2Ffiles", None, "GET", "must be 4xx"),
        ("encoded_dotdot", f"{gw}/{m}%2F..%2F..%2Ffiles", None, "GET", "must be 4xx"),
    ]


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--gateway", required=True, help="https://api.sprites.dev/v1/gateway/<slug>/<connection_id>")
    ap.add_argument("--model", default="gemini-4-neon")
    ap.add_argument("--expect-denied", action="store_true", help="Run from a NON-matching Sprite: all must be 403.")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    gw = a.gateway.rstrip("/")
    if not gw.startswith("https://api.sprites.dev/v1/gateway/"):
        print("refusing: --gateway must be a Sprites gateway URL", file=sys.stderr)
        return 2
    results = []
    for name, url, body, method, expect in cases(gw, a.model):
        r = call(url, body, method)
        r.update(case=name, method=method, path=url[len(gw):], expectation=expect)
        if a.expect_denied:
            r["ok"] = r.get("status") == 403
        elif expect.startswith("must"):
            r["ok"] = r.get("status") is not None and 400 <= r["status"] < 500
        results.append(r)
        print(f"{name:32s} {r.get('status')!s:5s} usage={'yes' if r.get('usage') else 'no '}  {expect}")
    report = {"gateway_prefix": gw.rsplit("/", 2)[0] + "/<slug>/<connection_id>", "model": a.model,
              "expect_denied": a.expect_denied, "results": results,
              "failures": [r["case"] for r in results if r.get("ok") is False]}
    if a.out:
        with open(a.out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2)
    print(json.dumps({"failures": report["failures"]}))
    return 1 if report["failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
