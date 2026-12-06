"""The published site tree is an allowlist, and the local check enforces it."""

from __future__ import annotations

import json
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.site_files import assemble, check, expand_allowlist

ROOT = Path(__file__).resolve().parent.parent


class CheckSiteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.site = Path(self.tmp.name) / "_site"
        assemble(ROOT, self.site)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_assembled_tree_passes_and_omits_private_files(self) -> None:
        self.assertEqual(check(ROOT, self.site), [])
        names = {p.relative_to(self.site).as_posix() for p in self.site.rglob("*") if p.is_file()}
        self.assertIn("index.html", names)
        self.assertIn("web/index.html", names)
        root_html = (self.site / "index.html").read_text(encoding="utf-8")
        self.assertIn('http-equiv="refresh"', root_html)
        self.assertIn('href="web/"', root_html)
        self.assertIn("Content-Security-Policy", root_html)
        self.assertNotIn("<script", root_html.lower())
        self.assertIn("dist/manifest.json", names)
        self.assertIn("dist/web/graph.json", names)
        self.assertIn("bin/srd", names)
        self.assertIn("skills/srd-2024/SKILL.md", names)
        self.assertNotIn("dist/srd2024.sqlite", names)
        self.assertFalse(any(name.startswith("src/") for name in names))
        self.assertFalse(any(name.startswith("tests/") for name in names))
        self.assertFalse(any(name.startswith(".git/") for name in names))
        self.assertFalse(any(name.endswith("mock-fonts.css") for name in names))
        # engine.opendm.dev (CoS 5958): the cards index, sitemap and robots.txt are published.
        self.assertIn("dist/cards/INDEX.md", names)
        self.assertIn("sitemap.xml", names)
        self.assertIn("robots.txt", names)
        self.assertFalse(any(name.startswith("dist/") and name.endswith((".xml", ".txt")) for name in names))
        self.assertFalse(any(name.startswith(("web/tabletop/", "srd-web")) or name == "bin/srd-web" for name in names))
        self.assertFalse(any(name.endswith(".sqlite") for name in names))
        script = subprocess.run(
            ["bash", str(ROOT / "scripts" / "check_site.sh"), str(self.site)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(script.returncode, 0, script.stderr)

    def test_file_outside_the_allowlist_fails(self) -> None:
        extra = self.site / "src" / "secret.py"
        extra.parent.mkdir()
        extra.write_text("nope\n", encoding="utf-8")
        errors = check(ROOT, self.site)
        self.assertTrue(any("outside allowlist: src/secret.py" in item for item in errors))

    def test_env_and_pem_files_fail(self) -> None:
        env = self.site / ".env"
        env.write_text("TOKEN=x\n", encoding="utf-8")
        pem = self.site / "web" / "id_rsa.pem"
        pem.write_text("-----BEGIN-----\n", encoding="utf-8")
        errors = "\n".join(check(ROOT, self.site))
        self.assertIn("sensitive file: .env", errors)
        self.assertIn("sensitive file: web/id_rsa.pem", errors)

    def test_over_5mb_fails(self) -> None:
        blob = self.site / "web" / "huge.js"
        blob.write_bytes(b"x" * (5 * 1024 * 1024 + 1))
        errors = check(ROOT, self.site)
        self.assertTrue(any(item.startswith("over 5 MB:") for item in errors))

    def test_manifest_dataset_mismatch_fails(self) -> None:
        path = self.site / "dist" / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["dataset_id"] = "not-the-dataset"
        manifest["counts"]["entities"] = 1
        path.write_text(json.dumps(manifest), encoding="utf-8")
        errors = "\n".join(check(ROOT, self.site))
        self.assertIn("dataset_id", errors)
        self.assertIn("counts.entities", errors)
        self.assertIn("does not match manifest", errors)

    def test_schema_version_mismatch_fails(self) -> None:
        path = self.site / "dist" / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["schema_version"] = "9"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        errors = "\n".join(check(ROOT, self.site))
        self.assertIn("schema_version", errors)

    def test_edges_count_mismatch_fails(self) -> None:
        path = self.site / "dist" / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["counts"]["edges"] = 1
        path.write_text(json.dumps(manifest), encoding="utf-8")
        errors = "\n".join(check(ROOT, self.site))
        self.assertIn("counts.edges", errors)
        self.assertIn("graph edge count", errors)

    def test_graph_and_index_cross_check_fails(self) -> None:
        index_path = self.site / "dist" / "web" / "index.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        index["entities"] = index["entities"][:2]
        index_path.write_text(json.dumps(index), encoding="utf-8")
        graph_path = self.site / "dist" / "web" / "graph.json"
        graph = json.loads(graph_path.read_text(encoding="utf-8"))
        graph["nodes"] = {"spells:fireball": graph["nodes"]["spells:fireball"]}
        graph["edges"] = graph["edges"][:4]
        graph_path.write_text(json.dumps(graph), encoding="utf-8")
        errors = "\n".join(check(ROOT, self.site))
        self.assertIn("index entity count", errors)
        self.assertIn("graph edge count", errors)
        self.assertIn("graph node count", errors)

    def test_missing_required_file_fails(self) -> None:
        (self.site / "web" / "app.js").unlink()
        errors = "\n".join(check(ROOT, self.site))
        self.assertIn("missing required file: web/app.js", errors)

    def test_site_symlink_fails(self) -> None:
        styles = self.site / "web" / "styles.css"
        styles.unlink()
        styles.symlink_to(self.site / "web" / "index.html")
        errors = "\n".join(check(ROOT, self.site))
        self.assertIn("symlink: web/styles.css", errors)

    def test_allowlisted_source_symlink_fails(self) -> None:
        link = self.site / "web" / "lib" / "zz-symlink-test.js"
        try:
            link.symlink_to(self.site / "web" / "lib" / "boot.js")
            with self.assertRaises(SystemExit) as caught:
                expand_allowlist(self.site)
            self.assertIn("symlink", str(caught.exception))
        finally:
            if link.is_symlink() or link.exists():
                link.unlink()

    def test_shell_script_is_executable(self) -> None:
        mode = (ROOT / "scripts" / "check_site.sh").stat().st_mode
        self.assertTrue(mode & stat.S_IXUSR)


class PublicHostTests(unittest.TestCase):
    """CoS 5958: engine.opendm.dev on Cloudflare Pages, with a sitemap and robots.txt for
    Cloudflare Search for Agents, all generated by the build; GitHub Pages is retired."""

    HOST = "https://engine.opendm.dev/"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.site = Path(self.tmp.name) / "_site"
        assemble(ROOT, self.site)
        self.cards = sorted(p.relative_to(self.site).as_posix()
                            for p in (self.site / "dist" / "cards").glob("*/*.md"))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_the_cards_index_links_every_card(self) -> None:
        import re

        index = (self.site / "dist" / "cards" / "INDEX.md").read_text(encoding="utf-8")
        linked = sorted("dist/cards/" + m for m in re.findall(r"\]\(([a-z0-9-]+/[^)]+\.md)\)", index))
        self.assertEqual(len(self.cards), 2029)
        self.assertEqual(linked, self.cards)
        self.assertIn("Creative Commons Attribution 4.0", index)

    def test_the_sitemap_lists_the_root_the_index_and_every_card_on_the_new_host(self) -> None:
        import xml.etree.ElementTree as ET

        ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
        locs = [el.text for el in ET.parse(self.site / "sitemap.xml").getroot().iter(f"{ns}loc")]
        self.assertEqual(locs[:2], [self.HOST, self.HOST + "dist/cards/INDEX.md"])
        self.assertEqual(sorted(locs[2:]), [self.HOST + c for c in self.cards])
        self.assertTrue(all(u.startswith(self.HOST) for u in locs))

    def test_robots_allows_cloudflare_ai_search_and_names_the_sitemap(self) -> None:
        robots = (self.site / "robots.txt").read_text(encoding="utf-8")
        self.assertIn("User-agent: Cloudflare-AI-Search\nAllow: /", robots)
        self.assertIn(f"Sitemap: {self.HOST}sitemap.xml", robots)
        self.assertNotIn("Disallow: /", robots)

    def test_a_sitemap_missing_a_card_fails_the_check(self) -> None:
        path = self.site / "sitemap.xml"
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if self.cards[0] not in ln]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        errors = check(ROOT, self.site)
        self.assertTrue(any("sitemap.xml is missing" in e and self.cards[0] in e for e in errors), errors)

    def test_the_committed_sitemap_and_robots_match_the_build(self) -> None:
        from srd2024.compiler.cards import render_robots, render_sitemap

        ids = [c[len("dist/cards/"):-len(".md")] for c in self.cards]
        self.assertEqual((ROOT / "dist" / "sitemap.xml").read_text(encoding="utf-8"), render_sitemap(ids))
        self.assertEqual((ROOT / "dist" / "robots.txt").read_text(encoding="utf-8"), render_robots())

    def test_no_workflow_can_publish_to_github_pages(self) -> None:
        workflows = ROOT / ".github" / "workflows"
        self.assertFalse((workflows / "pages.yml").exists())
        for wf in workflows.glob("*.y*ml"):
            text = wf.read_text(encoding="utf-8")
            for marker in ("deploy-pages", "upload-pages-artifact", "configure-pages", "pages: write"):
                self.assertNotIn(marker, text, f"{wf.name} can publish to GitHub Pages")

    def test_no_link_to_the_retired_github_pages_host(self) -> None:
        for rel in ("README.md", "pyproject.toml", "skills/srd-2024/SKILL.md", "web/index.html", "index.html"):
            path = ROOT / rel
            if path.is_file():
                self.assertNotIn("mischief-dev.github.io", path.read_text(encoding="utf-8"), rel)


class HeadersFileTests(unittest.TestCase):
    """CoS 5976: _headers ships at the site root with three security headers on /*."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.site = Path(self.tmp.name) / "_site"
        assemble(ROOT, self.site)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_headers_ships_at_the_root_with_the_three_headers_on_every_path(self) -> None:
        self.assertEqual(check(ROOT, self.site), [])
        text = (self.site / "_headers").read_text(encoding="utf-8")
        self.assertEqual(text.splitlines()[0], "/*")
        self.assertIn("  X-Content-Type-Options: nosniff", text)
        self.assertIn("  Content-Security-Policy: frame-ancestors 'none'", text)
        self.assertIn("  Referrer-Policy: strict-origin-when-cross-origin", text)

    def test_a_changed_or_missing_header_fails_the_check(self) -> None:
        path = self.site / "_headers"
        path.write_text(path.read_text(encoding="utf-8").replace("nosniff", "sniff"), encoding="utf-8")
        self.assertTrue(any("_headers must set" in e for e in check(ROOT, self.site)))
        path.unlink()
        self.assertIn("missing _headers", check(ROOT, self.site))

    def test_the_published_count_is_the_cto_approved_tree_plus_headers(self) -> None:
        names = {p.relative_to(self.site).as_posix() for p in self.site.rglob("*") if p.is_file()}
        self.assertEqual(len(names), 2093)  # 2,091 at 7da59cb (CoS 5960) + _headers + 404.html (CTO #317)
        self.assertIn("404.html", names)
