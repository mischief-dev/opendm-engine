"""Check a staged site tree before it is deployed (CI deploy pipeline, CTO spec 2.2 steps 3 and 5).

    python3 scripts/deploy/site_artifact_check.py SITE_DIR [--write-manifest | --verify-manifest]

- The tree is exactly the allowlist (scripts/site_files.py, root files included), with no symlinks.
- Its file count equals the pinned count in scripts/site_expected_count.txt. Growth is a
  reviewed change: update the pin in the same PR as the allowlist.
- No internal hostname or e-mail address appears in a published file. A hit prints the
  file name only, never the matched text.
- --write-manifest writes SITE_DIR/../site.sha256 (sha256sum format, sorted);
  --verify-manifest checks the tree against it, so the deploy job never trusts the artifact.
No network, no secrets.
"""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

from site_files import expand_allowlist  # noqa: E402

COUNT_FILE = REPO / "scripts" / "site_expected_count.txt"

# Internal details that must never ship on the public host.
INTERNAL = re.compile(
    r"alpha\.opendm|\.ts\.net|workers\.dev|sprites\.app|fly\.dev|op://|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bgh[pousr]_[A-Za-z0-9]{30,}|\bAKIA[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{30,}",
)
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
# Addresses the published files may carry (the SRD attribution names none; the vendored
# markdown-it is skipped for the e-mail pattern, as in Infra's hand deploy).
EMAIL_OK = re.compile(r"@(example\.(com|org|net)|users\.noreply\.github\.com)$")


def pinned_count() -> int:
    return int(COUNT_FILE.read_text(encoding="utf-8").strip())


def files_of(site: Path) -> tuple[set[str], list[str]]:
    names: set[str] = set()
    links: list[str] = []
    for p in site.rglob("*"):
        rel = p.relative_to(site).as_posix()
        if p.is_symlink():
            links.append(rel)
        elif p.is_file():
            names.add(rel)
    return names, links


def problems(site: Path) -> list[str]:
    errors: list[str] = []
    if not site.is_dir():
        return [f"no site directory: {site}"]
    expected = set(expand_allowlist(REPO))
    actual, links = files_of(site)
    errors += [f"symlink: {rel}" for rel in sorted(links)]
    errors += [f"not on the allowlist: {rel}" for rel in sorted(actual - expected)]
    errors += [f"allowlisted but missing: {rel}" for rel in sorted(expected - actual)]
    if len(actual) != pinned_count():
        errors.append(f"file count {len(actual)} != pinned {pinned_count()} (scripts/site_expected_count.txt)")
    for rel in sorted(actual):
        text = (site / rel).read_bytes().decode("utf-8", errors="replace")
        if INTERNAL.search(text):
            errors.append(f"internal detail in: {rel}")
        if not rel.startswith(("web/vendor/", "explorer/vendor/")):
            if any(not EMAIL_OK.search(m) for m in EMAIL.findall(text)):
                errors.append(f"e-mail address in: {rel}")
    return errors


def manifest_lines(site: Path) -> list[str]:
    names, _ = files_of(site)
    return [f"{hashlib.sha256((site / n).read_bytes()).hexdigest()}  {n}" for n in sorted(names)]


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    site = Path(argv[1]).resolve()
    errors = problems(site)
    manifest = site.parent / "site.sha256"
    if "--write-manifest" in argv[2:] and not errors:
        manifest.write_text("\n".join(manifest_lines(site)) + "\n", encoding="utf-8")
    if "--verify-manifest" in argv[2:]:
        want = manifest.read_text(encoding="utf-8").splitlines() if manifest.is_file() else []
        if want != manifest_lines(site):
            errors.append("the tree does not match site.sha256")
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"{site}: {pinned_count()} files, exactly the allowlist, no internal details")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
