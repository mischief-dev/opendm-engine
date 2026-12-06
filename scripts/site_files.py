"""Assemble and check the published site tree (Cloudflare Pages at https://engine.opendm.dev/).

The allowlist is the only set of files that may be published. It is the
runtime set the browser fetches or that the footer links to: the static
landing page at /, the static explorer mapped from web/ to explorer/,
Cloudflare Pages _redirects and _headers, the generated catalog and cards
(with the cards index), the two local tools the footer names, the skill
page, and the generated sitemap.xml and robots.txt that the build writes
and publishes at the site root. The SQLite database, sources, tests, and
design mocks are not on it.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
from pathlib import Path

# Explicit publish set (repo-relative globs). Globs only name runtime files; they are not a denylist.
ALLOWLIST = (
    "_headers",
    "404.html",  # CTO ruling (1): Pages serves this for excluded paths, never index.html
    "web/index.html",
    "web/styles.css",
    "web/app.js",
    "web/lib/*.js",
    "web/vendor/markdown-it/markdown-it.esm.min.mjs",
    "web/vendor/markdown-it/LICENSE",
    "dist/manifest.json",
    "dist/web/index.json",
    "dist/web/graph.json",
    "dist/web/types/*.json",
    "dist/cards/INDEX.md",
    "dist/cards/*/*.md",
    "dist/replays/index.json",
    "dist/replays/*.trace.json",
    "bin/srd",
    "bin/srd-mcp",
    "skills/srd-2024/SKILL.md",
)

# Repo-prefix -> site-prefix mapping applied when staging ALLOWLIST files.
PREFIX_MAP = (
    ("web/", "explorer/"),
)

# Published at the site root: site path -> repo path.
ROOT_FILES = {
    "_redirects": "site/_redirects",
    "index.html": "site/index.html",
    "landing.css": "site/landing.css",
    "og-engine.png": "site/og-engine.png",
    "robots.txt": "dist/robots.txt",
    "sitemap.xml": "dist/sitemap.xml",
}
SITE_URL = "https://engine.opendm.dev/"

MAX_BYTES = 5 * 1024 * 1024
EXPECTED_DATASET_ID = "srd-2024-5.2"
EXPECTED_SCHEMA_VERSION = "1"
EXPECTED_ENTITIES = 2029
EXPECTED_EDGES = 7614

SENSITIVE = re.compile(
    r"(^|/)\.env($|[._-])"
    r"|(^|/)\.pem$"
    r"|\.(pem|key|p12|pfx|keystore)$"
    r"|(^|/)id_rsa($|\.)"
    r"|(^|/)[^/]*\.pem$"
    r"|(^|/)[^/]*private.*\.key$",
    re.IGNORECASE,
)


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _refuse_symlink(repo: Path, path: Path) -> None:
    current = path
    while True:
        if current.is_symlink():
            rel = current.relative_to(repo).as_posix() if current.is_relative_to(repo) else str(current)
            raise SystemExit(f"allowlisted path is a symlink: {rel}")
        if current == repo or current == current.parent:
            break
        current = current.parent


def _repo_to_site(repo_rel: str) -> str:
    for src_prefix, dst_prefix in PREFIX_MAP:
        if repo_rel.startswith(src_prefix):
            return dst_prefix + repo_rel[len(src_prefix):]
    return repo_rel


def _site_to_repo(site_rel: str) -> str:
    if site_rel in ROOT_FILES:
        return ROOT_FILES[site_rel]
    for src_prefix, dst_prefix in PREFIX_MAP:
        if site_rel.startswith(dst_prefix):
            return src_prefix + site_rel[len(dst_prefix):]
    return site_rel


def expand_allowlist(repo: Path) -> list[str]:
    """Return site-relative paths matched by the allowlist, in sorted order."""
    found: list[str] = []
    for pattern in ALLOWLIST:
        matches = sorted(p for p in repo.glob(pattern) if p.is_file() or p.is_symlink())
        if not matches:
            raise SystemExit(f"allowlist pattern matched nothing: {pattern}")
        for path in matches:
            _refuse_symlink(repo, path)
            rel = _repo_to_site(path.relative_to(repo).as_posix())
            if rel not in found:
                found.append(rel)
    for site_rel, repo_rel in ROOT_FILES.items():
        path = repo / repo_rel
        _refuse_symlink(repo, path)
        if not path.is_file():
            hint = " (run bin/srd-build)" if repo_rel.startswith("dist/") else ""
            raise SystemExit(f"root file is missing: {repo_rel}{hint}")
        found.append(site_rel)
    return sorted(found)


def source_path(repo: Path, rel: str) -> Path:
    """The repo file a site path is copied from."""
    return repo / _site_to_repo(rel)


def _render_landing_html(repo: Path, template: str) -> str:
    manifest_path = repo / "dist" / "manifest.json"
    if not manifest_path.is_file():
        raise SystemExit("dist/manifest.json is missing (run bin/srd-build)")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    counts = manifest.get("counts") or {}
    entities = int(counts["entities"])
    edges = int(counts["edges"])
    types = len(manifest.get("resource_types") or [])
    return (
        template
        .replace("{N}", f"{entities:,}")
        .replace("{T}", f"{types:,}")
        .replace("{E}", f"{edges:,}")
    )


def assemble(repo: Path, site: Path) -> list[str]:
    """Copy the allowlist into site and return the relative paths."""
    paths = expand_allowlist(repo)
    if site.exists():
        shutil.rmtree(site)
    for rel in paths:
        src = source_path(repo, rel)
        dest = site / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if rel == "index.html":
            rendered = _render_landing_html(repo, src.read_text(encoding="utf-8"))
            dest.write_text(rendered, encoding="utf-8")
        else:
            shutil.copy2(src, dest)
    return paths


def _sensitive(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    if name == ".env" or name.startswith(".env."):
        return True
    return SENSITIVE.search(rel) is not None


def check(repo: Path, site: Path) -> list[str]:
    """Return a list of problems. An empty list means the tree may be uploaded."""
    errors: list[str] = []
    if not site.is_dir():
        return [f"site directory is missing: {site}"]
    try:
        expected = set(expand_allowlist(repo))
    except SystemExit as exc:
        return [str(exc)]

    actual: list[str] = []
    for path in site.rglob("*"):
        rel = path.relative_to(site).as_posix()
        if path.is_symlink():
            errors.append(f"symlink: {rel}")
            continue
        if not path.is_file():
            continue
        actual.append(rel)
        if rel not in expected:
            errors.append(f"outside allowlist: {rel}")
        if path.stat().st_size > MAX_BYTES:
            errors.append(f"over 5 MB: {rel}")
        if _sensitive(rel):
            errors.append(f"sensitive file: {rel}")
    for rel in sorted(expected - set(actual)):
        errors.append(f"missing required file: {rel}")
    errors.extend(_check_manifest(site))
    errors.extend(_check_replays(site))
    errors.extend(_check_sitemap(site))
    errors.extend(_check_headers(site))
    errors.extend(_check_redirects(site))
    errors.extend(_check_landing(site))
    return errors


EXPECTED_REDIRECTS = [
    ("/web", "/explorer/", "301"),
    ("/web/", "/explorer/", "301"),
    ("/web/index.html", "/explorer/", "301"),
    ("/web/*", "/explorer/:splat", "301"),
]


def _check_redirects(site: Path) -> list[str]:
    path = site / "_redirects"
    if not path.is_file():
        return ["missing _redirects"]
    rows: list[tuple[str, str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) != 3:
            return [f"_redirects has malformed line: {line!r}"]
        rows.append((parts[0], parts[1], parts[2]))
    if rows != EXPECTED_REDIRECTS:
        return [f"_redirects must match {EXPECTED_REDIRECTS}, got {rows}"]
    return []


_FORBIDDEN_OPENDM_HOST = re.compile(r"https?://(?:www\.|alpha\.)?opendm\.dev(?:/|[\"'\s<>)]|$)", re.IGNORECASE)


def _check_landing(site: Path) -> list[str]:
    path = site / "index.html"
    if not path.is_file():
        return ["missing index.html"]
    html = path.read_text(encoding="utf-8")
    errors: list[str] = []
    if re.search(r"http-equiv\s*=\s*[\"']?refresh", html, re.IGNORECASE):
        errors.append("index.html must not use meta refresh")
    for token in ("{N}", "{T}", "{E}"):
        if token in html:
            errors.append(f"index.html has unrendered placeholder: {token}")
    if '<link rel="canonical" href="https://engine.opendm.dev/">' not in html:
        errors.append("index.html missing canonical link for https://engine.opendm.dev/")
    if "<h1>The OpenDM Rules Engine</h1>" not in html:
        errors.append("index.html missing expected <h1>")
    if "System Reference Document 5.2" not in html or "Creative Commons Attribution 4.0 International License" not in html:
        errors.append("index.html missing SRD 5.2 CC-BY-4.0 attribution")
    if re.search(r"\sstyle\s*=", html, re.IGNORECASE):
        errors.append("index.html must not contain inline style= attributes")
    if _FORBIDDEN_OPENDM_HOST.search(html):
        errors.append("index.html must not link to opendm.dev or alpha.opendm.dev")
    ld_match = re.search(r'<script\s+type="application/ld\+json">\s*(.*?)\s*</script>', html, re.DOTALL)
    if not ld_match:
        errors.append("index.html missing application/ld+json block")
    else:
        try:
            json.loads(ld_match.group(1))
        except json.JSONDecodeError as exc:
            errors.append(f"index.html JSON-LD is invalid JSON: {exc}")
    explorer_html = site / "explorer" / "index.html"
    if explorer_html.is_file():
        ehtml = explorer_html.read_text(encoding="utf-8")
        if '<link rel="canonical" href="https://engine.opendm.dev/explorer/">' not in ehtml:
            errors.append("explorer/index.html missing canonical link for https://engine.opendm.dev/explorer/")
    return errors


# CoS 5976 (CTO-approved): the Cloudflare Pages _headers file sets exactly these on every path.
HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}


def _check_headers(site: Path) -> list[str]:
    path = site / "_headers"
    if not path.is_file():
        return ["missing _headers"]
    rules: dict[str, dict[str, str]] = {}
    current = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            current = rules.setdefault(line.strip(), {})
        elif current is not None:
            name, _, value = line.strip().partition(":")
            current[name.strip()] = value.strip()
        else:
            return ["_headers sets a header before any path"]
    if rules != {"/*": HEADERS}:
        return [f"_headers must set exactly {HEADERS} on /*, got {rules}"]
    return []


def _check_sitemap(site: Path) -> list[str]:
    """The sitemap lists the root, the cards index and exactly the staged cards, under SITE_URL;
    robots.txt allows Cloudflare-AI-Search and points at the sitemap."""
    import xml.etree.ElementTree as ET

    errors: list[str] = []
    try:
        tree = ET.parse(site / "sitemap.xml")
    except (OSError, ET.ParseError) as exc:
        return [f"sitemap.xml is not readable XML: {exc}"]
    ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    locs = [el.text or "" for el in tree.getroot().iter(f"{ns}loc")]
    if len(locs) != len(set(locs)):
        errors.append("sitemap.xml lists a URL twice")
    want = {SITE_URL, f"{SITE_URL}dist/cards/INDEX.md"}
    want |= {f"{SITE_URL}{p.relative_to(site).as_posix()}" for p in (site / "dist" / "cards").glob("*/*.md")}
    for url in sorted(set(locs) - want):
        errors.append(f"sitemap.xml lists a URL that is not published: {url}")
    for url in sorted(want - set(locs)):
        errors.append(f"sitemap.xml is missing: {url}")
    robots = (site / "robots.txt").read_text(encoding="utf-8") if (site / "robots.txt").is_file() else ""
    if "User-agent: Cloudflare-AI-Search" not in robots:
        errors.append("robots.txt does not name Cloudflare-AI-Search")
    if f"Sitemap: {SITE_URL}sitemap.xml" not in robots:
        errors.append("robots.txt does not point at the sitemap")
    if any(line.strip().lower().startswith("disallow: /") and line.strip() != "Disallow:" for line in robots.splitlines()):
        errors.append("robots.txt disallows a path")
    return errors


def _check_replays(site: Path) -> list[str]:
    """The replay index must list exactly the staged traces, each under 5 MB, by SHA-256."""
    replay_dir = site / "dist" / "replays"
    index_path = replay_dir / "index.json"
    if not index_path.is_file():
        return ["missing dist/replays/index.json"]
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"replays/index.json is not JSON: {exc}"]
    if not isinstance(index, dict) or index.get("schema_version") != "1":
        return ["replays/index.json schema_version is not '1'"]
    if index.get("dataset_id") != EXPECTED_DATASET_ID:
        return [f"replays/index.json dataset_id is {index.get('dataset_id')!r}"]
    rows = index.get("replays")
    if not isinstance(rows, list):
        return ["replays/index.json replays is not a list"]
    errors: list[str] = []
    listed: set[str] = set()
    for row in rows:
        name = row.get("file") if isinstance(row, dict) else None
        if not isinstance(name, str) or "/" in name or not name.endswith(".trace.json"):
            errors.append(f"replays/index.json has a bad file entry: {name!r}")
            continue
        listed.add(name)
        path = replay_dir / name
        if not path.is_file():
            errors.append(f"replay listed but not staged: {name}")
            continue
        data = path.read_bytes()
        if len(data) > MAX_BYTES:
            errors.append(f"over 5 MB: dist/replays/{name}")
        if hashlib.sha256(data).hexdigest() != row.get("sha256"):
            errors.append(f"replay sha256 does not match index: {name}")
    staged = {p.name for p in replay_dir.glob("*.trace.json")}
    for name in sorted(staged - listed):
        errors.append(f"replay staged but not in index: {name}")
    return errors


def _check_manifest(site: Path) -> list[str]:
    manifest_path = site / "dist" / "manifest.json"
    index_path = site / "dist" / "web" / "index.json"
    graph_path = site / "dist" / "web" / "graph.json"
    errors: list[str] = []
    if not manifest_path.is_file():
        return ["missing dist/manifest.json"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"manifest.json is not JSON: {exc}"]
    if manifest.get("schema_version") != EXPECTED_SCHEMA_VERSION:
        errors.append(
            f"manifest schema_version is {manifest.get('schema_version')!r} "
            f"(expected {EXPECTED_SCHEMA_VERSION!r})"
        )
    if manifest.get("dataset_id") != EXPECTED_DATASET_ID:
        errors.append(
            f"manifest dataset_id is {manifest.get('dataset_id')!r} "
            f"(expected {EXPECTED_DATASET_ID!r})"
        )
    counts = manifest.get("counts") if isinstance(manifest.get("counts"), dict) else {}
    if counts.get("entities") != EXPECTED_ENTITIES:
        errors.append(
            f"manifest counts.entities is {counts.get('entities')!r} "
            f"(expected {EXPECTED_ENTITIES})"
        )
    if counts.get("edges") != EXPECTED_EDGES:
        errors.append(
            f"manifest counts.edges is {counts.get('edges')!r} (expected {EXPECTED_EDGES})"
        )
    if index_path.is_file():
        try:
            index = json.loads(index_path.read_text(encoding="utf-8"))
            entities = index.get("entities")
            count = len(entities) if isinstance(entities, list) else None
            if count != counts.get("entities"):
                errors.append(
                    f"index entity count {count} does not match manifest counts.entities "
                    f"{counts.get('entities')}"
                )
        except json.JSONDecodeError as exc:
            errors.append(f"index.json is not JSON: {exc}")
    if graph_path.is_file():
        try:
            graph = json.loads(graph_path.read_text(encoding="utf-8"))
            edges = graph.get("edges")
            nodes = graph.get("nodes")
            edge_count = len(edges) if isinstance(edges, list) else None
            node_count = len(nodes) if isinstance(nodes, dict) else None
            if edge_count != counts.get("edges"):
                errors.append(
                    f"graph edge count {edge_count} does not match manifest counts.edges "
                    f"{counts.get('edges')}"
                )
            if node_count != counts.get("entities"):
                errors.append(
                    f"graph node count {node_count} does not match manifest counts.entities "
                    f"{counts.get('entities')}"
                )
        except json.JSONDecodeError as exc:
            errors.append(f"graph.json is not JSON: {exc}")
    return errors


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in {"assemble", "check"}:
        print("usage: site_files.py assemble|check <site-dir>", file=sys.stderr)
        return 2
    repo = repo_root()
    site = Path(argv[2]).resolve() if len(argv) > 2 else repo / "_site"
    if argv[1] == "assemble":
        paths = assemble(repo, site)
        print(f"assembled {len(paths)} files into {site}")
        return 0
    errors = check(repo, site)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"{site} matches the allowlist")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
