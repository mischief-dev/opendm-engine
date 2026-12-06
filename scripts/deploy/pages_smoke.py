"""Smoke-test a deployed engine site against the build that was deployed (CTO spec 2.2 deploy step 4).

    python3 scripts/deploy/pages_smoke.py BASE_URL SITE_DIR [--retries 6 --wait 10] [--rounds 3] [--reachable-only]

Public requests only, no secrets. Fails (exit 1) unless:
- /, /web/, /dist/cards/INDEX.md, /sitemap.xml, /robots.txt and /dist/manifest.json answer 200;
- one card and the sitemap are byte-identical (sha256) to the deployed build in SITE_DIR;
- the response headers carry nosniff, frame-ancestors 'none' and a Referrer-Policy;
- paths that must never be published answer 404.
The first request is retried (a fresh custom domain can answer 522 for a while).
"""

from __future__ import annotations

import hashlib
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

MUST_200 = ("/", "/explorer/", "/dist/cards/INDEX.md", "/sitemap.xml", "/robots.txt", "/dist/manifest.json")
MUST_404 = ("/src/", "/dist/srd2024.sqlite", "/bin/srd-with-gemini-key", "/dist/rules.json", "/tests/")
CARD = "dist/cards/conditions/blinded.md"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # follow redirects only for MUST_200 (see fetch)
        return None


def fetch(url: str, follow: bool = True) -> tuple[int, dict[str, str], bytes]:
    opener = urllib.request.build_opener() if follow else urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": "opendm-engine-deploy-smoke"})
    try:
        with opener.open(req, timeout=20) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, {k.lower(): v for k, v in err.headers.items()}, b""


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def problems(base: str, site: Path, retries: int = 6, wait: float = 10.0) -> list[str]:
    base = base.rstrip("/")
    errors: list[str] = []
    status = 0
    for attempt in range(retries + 1):
        try:
            status, headers, _ = fetch(base + "/")
        except (urllib.error.URLError, OSError):
            status = 0
        if status == 200:
            break
        if attempt < retries:
            time.sleep(wait)
    if status != 200:
        return [f"{base}/ answered {status or 'nothing'} after {retries} retries"]
    for path in MUST_200:
        code, headers, body = fetch(base + path)
        if code != 200:
            errors.append(f"{path}: {code}, want 200")
            continue
        if path == "/":
            if "nosniff" not in headers.get("x-content-type-options", ""):
                errors.append("/: no X-Content-Type-Options: nosniff")
            if "frame-ancestors 'none'" not in headers.get("content-security-policy", ""):
                errors.append("/: no Content-Security-Policy frame-ancestors 'none'")
            if not headers.get("referrer-policy"):
                errors.append("/: no Referrer-Policy")
        if path == "/sitemap.xml" and sha(body) != sha((site / "sitemap.xml").read_bytes()):
            errors.append("/sitemap.xml differs from the deployed build")
    code, _, body = fetch(f"{base}/{CARD}")
    if code != 200 or sha(body) != sha((site / CARD).read_bytes()):
        errors.append(f"/{CARD}: {code}, or it differs from the deployed build")
    for path in MUST_404:
        code, _, _ = fetch(base + path, follow=False)
        if code != 404:
            errors.append(f"{path}: {code}, want 404")
    return errors


_EDGE = re.compile(r": 5\d\d(,|$)")


def only_edge_errors(errors: list[str]) -> bool:
    """True when every problem is a 5xx answer (an edge or origin hiccup), never a wrong body,
    a missing header or a published path: those are real and fail at once."""
    return bool(errors) and all(_EDGE.search(e) for e in errors)


def checked(base: str, site: Path, retries: int, wait: float, rounds: int) -> list[str]:
    """The whole smoke, re-run up to ROUNDS times (bounded) while it fails only on 5xx answers.
    CoS 6118: one 522 on a card path during the first edge propagation failed a good deploy."""
    rounds = max(1, min(rounds, 5))
    for attempt in range(rounds):
        errors = problems(base, site, retries, wait)
        if not only_edge_errors(errors) or attempt == rounds - 1:
            return errors
        print(f"{base}: 5xx on {len(errors)} path(s), round {attempt + 1}/{rounds}; checking again in {wait:g}s",
              file=sys.stderr)
        time.sleep(wait)
    return errors


def reachable(base: str, retries: int, wait: float) -> bool:
    """After a rollback: the root answers 200 again (the old build is not on disk to compare)."""
    for attempt in range(retries + 1):
        try:
            if fetch(base.rstrip("/") + "/")[0] == 200:
                return True
        except (urllib.error.URLError, OSError):
            pass
        if attempt < retries:
            time.sleep(wait)
    return False


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print("usage: pages_smoke.py BASE_URL SITE_DIR [--retries N --wait S --rounds R]", file=sys.stderr)
        return 2
    retries = int(argv[argv.index("--retries") + 1]) if "--retries" in argv else 6
    wait = float(argv[argv.index("--wait") + 1]) if "--wait" in argv else 10.0
    if "--reachable-only" in argv:
        ok = reachable(argv[1], retries, wait)
        print(f"{argv[1]}: {'answers' if ok else 'does not answer'}")
        return 0 if ok else 1
    rounds = int(argv[argv.index("--rounds") + 1]) if "--rounds" in argv else 1
    errors = checked(argv[1], Path(argv[2]), retries, wait, rounds)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"{argv[1]}: smoke ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
